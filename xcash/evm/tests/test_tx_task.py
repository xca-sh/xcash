import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from web3 import Web3
from web3.exceptions import ContractLogicError
from web3.exceptions import TransactionNotFound

from chains.adapters import TxCheckStatus
from chains.constants import ChainCode
from chains.models import Address
from chains.models import AddressUsage
from chains.models import ChainType
from chains.models import TxHash
from chains.models import TxTask
from chains.models import TxTaskStatus
from chains.models import TxTaskType
from chains.models import Wallet
from evm.models import EvmTxTask
from evm.tests._fixtures import make_evm_chain


class EvmTxTaskTests(TestCase):
    def test_next_nonce_returns_count_of_existing_tasks(self):
        # nonce 基于已有任务数量推算，事务回滚时自动复用，不会产生空洞。
        chain = make_evm_chain(
            code=ChainCode.BSC,
            rpc="http://localhost:8545",
        )
        wallet = Wallet.objects.create()
        addr = Address.objects.create(
            wallet=wallet,
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address="0x0000000000000000000000000000000000000F01",
        )

        # 无任何任务时 nonce 应从 0 开始
        self.assertEqual(EvmTxTask._next_nonce(addr, chain), 0)

        # 创建一个任务后 nonce 应为 1
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash="0x" + "a1" * 32,
            status=TxTaskStatus.QUEUED,
        )
        EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            to="0x0000000000000000000000000000000000000002",
            value=0,
            nonce=0,
            gas=21000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x00",
        )
        self.assertEqual(EvmTxTask._next_nonce(addr, chain), 1)

    def test_broadcast_records_last_attempt_without_marking_completion(self):
        # EVM 主执行对象只记录发送尝试；是否上链由统一父任务状态推进。
        chain = make_evm_chain(
            code=ChainCode.Polygon,
            rpc="http://localhost:8545",
        )
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                # 余额覆盖 2 * erc20_transfer_gas 阈值即可通过主动检查
                get_balance=Mock(return_value=10**18),
                estimate_gas=Mock(return_value=21_000),
                send_raw_transaction=Mock(),
            ),
        )
        wallet = Wallet.objects.create()
        addr = Address.objects.create(
            wallet=wallet,
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address="0x0000000000000000000000000000000000000001",
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to="0x0000000000000000000000000000000000000002",
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        tx_task.refresh_from_db()
        self.assertIsNotNone(tx_task.last_attempt_at)

    @patch.object(Address, "sign_evm_transaction")
    def test_first_broadcast_signs_with_five_percent_gas_price_bump(self, sign_mock):
        chain = make_evm_chain(
            code=ChainCode.Polygon,
            rpc="http://localhost:8545",
        )
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=100,
                get_balance=Mock(return_value=10**18),
                send_raw_transaction=Mock(),
            ),
        )
        sign_mock.return_value = SimpleNamespace(
            tx_hash="0x" + "a5" * 32,
            raw_transaction="0x02",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000105"
            ),
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotDeploy,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=Web3.to_checksum_address("0x" + "b5" * 20),
            value=0,
            gas=120_000,
            data="0xdeadbeef",
        )

        tx_task.broadcast()

        tx_task.refresh_from_db()
        self.assertEqual(tx_task.gas_price, 105)
        self.assertEqual(
            sign_mock.call_args.kwargs["tx_dict"]["gasPrice"],
            105,
        )

    def test_broadcast_preflight_skips_send_when_sender_balance_insufficient(self):
        chain = make_evm_chain(
            code=ChainCode.ArbitrumOne,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000199"
            ),
        )
        estimate_gas_mock = Mock()
        send_raw_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_transaction_receipt=Mock(
                    side_effect=TransactionNotFound("0x" + "d" * 64)
                ),
                get_balance=Mock(return_value=1),
                estimate_gas=estimate_gas_mock,
                send_raw_transaction=send_raw_mock,
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000200"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash="0x" + "d" * 64,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        base_task.refresh_from_db()
        tx_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.QUEUED)
        estimate_gas_mock.assert_not_called()
        send_raw_mock.assert_not_called()
        self.assertIsNotNone(tx_task.last_attempt_at)

    def test_broadcast_does_not_estimate_gas_before_send(self):
        chain = make_evm_chain(
            code=ChainCode.Optimism,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=0,
            address_index=0,
            address=Web3.to_checksum_address("0x" + "75" * 20),
        )
        estimate_gas_mock = Mock(side_effect=ContractLogicError("execution reverted"))
        send_raw_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_balance=Mock(return_value=10**18),
                estimate_gas=estimate_gas_mock,
                send_raw_transaction=send_raw_mock,
            )
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=Web3.to_checksum_address("0x" + "76" * 20),
            value=0,
            data="0xdeadbeef",
            gas=100_000,
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        task.broadcast()

        estimate_gas_mock.assert_not_called()
        send_raw_mock.assert_called_once()
        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_broadcast_preflight_success_proceeds_to_send(self):
        # pre-flight 通过时继续进入 send_raw_transaction 流程，base_task 进入 SUBMITTED。
        chain = make_evm_chain(
            code=ChainCode.Base,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000401"
            ),
        )
        estimate_gas_mock = Mock(return_value=21_000)
        send_raw_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                # 余额充足：主动阈值通过
                get_balance=Mock(return_value=10**19),
                estimate_gas=estimate_gas_mock,
                send_raw_transaction=send_raw_mock,
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000402"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        base_task.refresh_from_db()
        tx_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)
        estimate_gas_mock.assert_not_called()
        send_raw_mock.assert_called_once()
        self.assertIsNotNone(tx_task.last_attempt_at)

    def test_broadcast_preflight_buffer_uses_task_gas_for_contract_call(self):
        # CONTRACT_CALL 的主动余额阈值按任务自身 gas 计算；余额刚好覆盖
        # 2 * task_gas * gas_price 时应通过并进入真实广播。
        chain = make_evm_chain(
            code=ChainCode.Base,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000411"
            ),
        )
        gas_price = 1_000
        value = 0
        estimate_gas_mock = Mock(return_value=21_000)
        send_raw_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=gas_price,
                get_balance=Mock(return_value=2 * 21_000 * gas_price),
                estimate_gas=estimate_gas_mock,
                send_raw_transaction=send_raw_mock,
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000412"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=value,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=gas_price,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        estimate_gas_mock.assert_not_called()
        send_raw_mock.assert_called_once()

    def test_broadcast_preflight_contract_call_passes_at_exact_task_gas_buffer(self):
        # CONTRACT_CALL 使用任务自定义 gas；余额刚好等于新公式阈值时应通过。
        chain = make_evm_chain(
            code=ChainCode.Ethereum,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000421"
            ),
        )
        gas_price = 1_000
        task_gas = 45_000
        estimate_gas_mock = Mock(return_value=task_gas)
        send_raw_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=gas_price,
                get_balance=Mock(return_value=2 * task_gas * gas_price),
                estimate_gas=estimate_gas_mock,
                send_raw_transaction=send_raw_mock,
            )
        )
        contract = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000422"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=contract,
            value=0,
            data="0xdeadbeef",
            gas=task_gas,
            gas_price=gas_price,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        estimate_gas_mock.assert_not_called()
        send_raw_mock.assert_called_once()

    def test_balance_preflight_uses_signed_gas_price_not_current_lower_price(self):
        chain = make_evm_chain(
            code=ChainCode.Optimism,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=0,
            address_index=0,
            address=Web3.to_checksum_address("0x" + "a1" * 20),
        )
        send_raw_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_balance=Mock(return_value=42_000),
                send_raw_transaction=send_raw_mock,
            )
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=Web3.to_checksum_address("0x" + "a2" * 20),
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=10,
            signed_payload="0x7261772d6279746573",
        )

        task.broadcast()

        send_raw_mock.assert_not_called()
        base_task.refresh_from_db()
        assert base_task.status == TxTaskStatus.QUEUED

    def test_broadcast_skips_submitted_task(self):
        chain = make_evm_chain(
            code=ChainCode.ArbitrumOne,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000403"
            ),
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.SUBMITTED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=Web3.to_checksum_address("0x" + "a2" * 20),
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        tx_task.refresh_from_db()
        self.assertIsNone(tx_task.last_attempt_at)
        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    @patch.object(EvmTxTask, "is_pipeline_full", return_value=True)
    def test_submitted_rebroadcast_ignores_pipeline_full(self, _pipeline_full_mock):
        # 低 nonce 的 SUBMITTED 任务超时重播是为了释放同地址 pipeline；
        # 如果它也被 pipeline_full 阻断，满 pipeline 会无法自愈。
        chain = make_evm_chain(
            code=ChainCode.ArbitrumOne,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000404"
            ),
        )
        send_raw_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_balance=Mock(return_value=10**19),
                estimate_gas=Mock(return_value=21_000),
                send_raw_transaction=send_raw_mock,
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000405"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.SUBMITTED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.rebroadcast_submitted()

        send_raw_mock.assert_called_once()

    @patch.object(Address, "sign_evm_transaction")
    def test_rebroadcast_bumps_gas_price_by_125_percent(self, sign_mock):
        chain = make_evm_chain(
            code=ChainCode.Anvil,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=0,
            address_index=0,
            address=Web3.to_checksum_address("0x" + "a3" * 20),
        )
        sign_mock.return_value = SimpleNamespace(
            tx_hash="0x" + "a4" * 32,
            raw_transaction="0x02",
        )
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=105,
                get_balance=Mock(return_value=10**18),
                send_raw_transaction=Mock(),
            )
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash="0x" + "a5" * 32,
            status=TxTaskStatus.SUBMITTED,
        )
        task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=Web3.to_checksum_address("0x" + "a6" * 20),
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=100,
            signed_payload="0x01",
        )

        task.rebroadcast_submitted()

        tx_dict = sign_mock.call_args.kwargs["tx_dict"]
        assert tx_dict["gasPrice"] == 113

    def test_broadcast_keeps_fee_too_low_error_retryable_without_finalizing(self):
        chain = make_evm_chain(
            code=ChainCode.Ethereum,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000103"
            ),
        )
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_balance=Mock(return_value=10**18),
                estimate_gas=Mock(return_value=21_000),
                send_raw_transaction=Mock(
                    side_effect=RuntimeError("replacement transaction underpriced")
                ),
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000104"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash="0x" + "2" * 64,
            status=TxTaskStatus.SUBMITTED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        with self.assertRaisesMessage(
            RuntimeError,
            "replacement transaction underpriced",
        ):
            tx_task.rebroadcast_submitted()

        base_task.refresh_from_db()
        tx_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_broadcast_reraises_nonce_too_low_without_marking_submitted(self):
        chain = make_evm_chain(
            code=ChainCode.BSC,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000105"
            ),
        )
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_balance=Mock(return_value=10**18),
                estimate_gas=Mock(return_value=21_000),
                send_raw_transaction=Mock(side_effect=RuntimeError("nonce too low")),
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000106"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash="0x" + "3" * 64,
            status=TxTaskStatus.SUBMITTED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        with self.assertRaisesMessage(RuntimeError, "nonce too low"):
            tx_task.rebroadcast_submitted()

        base_task.refresh_from_db()
        tx_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_broadcast_blocks_higher_nonce_until_lower_nonce_settles(self):
        chain = make_evm_chain(
            code=ChainCode.Polygon,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000107"
            ),
        )
        send_raw_transaction_mock = Mock()
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                send_raw_transaction=send_raw_transaction_mock,
            )
        )
        lower_recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000108"
        )
        lower_base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        EvmTxTask.objects.create(
            base_task=lower_base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=lower_recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000109"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=1,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        send_raw_transaction_mock.assert_not_called()
        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.QUEUED)
        self.assertIsNone(tx_task.last_attempt_at)

    def test_broadcast_treats_already_known_as_idempotent_success(self):
        chain = make_evm_chain(
            code=ChainCode.ArbitrumOne,
            rpc="http://localhost:8545",
        )
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000107"
            ),
        )
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_balance=Mock(return_value=10**18),
                estimate_gas=Mock(return_value=21_000),
                get_transaction_receipt=Mock(
                    side_effect=TransactionNotFound("0x" + "4" * 64)
                ),
                send_raw_transaction=Mock(side_effect=RuntimeError("already known")),
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000108"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash="0x" + "4" * 64,
            status=TxTaskStatus.QUEUED,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        tx_task.broadcast()

        base_task.refresh_from_db()
        tx_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_queued_task_with_existing_hash_recovers_from_confirmed_receipt(self):
        """首播已被节点接受但阶段仍是 QUEUED 时，应先查 receipt 自愈而不是重发。"""
        chain = make_evm_chain(code=ChainCode.Anvil)
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000109"
            ),
        )
        tx_hash = "0x" + "5" * 64
        send_raw_mock = Mock()
        receipt = {"status": 1, "blockNumber": 100, "logs": []}
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_transaction_receipt=Mock(return_value=receipt),
                get_balance=Mock(return_value=0),
                estimate_gas=Mock(return_value=21_000),
                send_raw_transaction=send_raw_mock,
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000110"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash=tx_hash,
            status=TxTaskStatus.QUEUED,
        )
        TxHash.objects.create(
            tx_task=base_task,
            chain=chain,
            hash=tx_hash,
            version=0,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        with patch(
            "evm.poller.EvmTaskPoller.process_succeeded_receipt"
        ) as process_mock:
            tx_task.broadcast()

        send_raw_mock.assert_not_called()
        process_mock.assert_called_once()
        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def _make_recover_task(self, *, chain, receipt_status: int, block_number: int):
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000120"
            ),
        )
        tx_hash = "0x" + "7" * 64
        block_hash = "0x" + "77" * 32
        receipt = {
            "status": receipt_status,
            "blockNumber": block_number,
            "blockHash": block_hash,
            "logs": [],
        }
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_transaction_receipt=Mock(return_value=receipt),
                get_block=Mock(return_value={"hash": block_hash}),
                get_balance=Mock(return_value=0),
                send_raw_transaction=Mock(),
            )
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash=tx_hash,
            status=TxTaskStatus.QUEUED,
        )
        TxHash.objects.create(tx_task=base_task, chain=chain, hash=tx_hash, version=0)
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=Web3.to_checksum_address("0x0000000000000000000000000000000000000121"),
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )
        return base_task, tx_task

    def test_recover_status_zero_unconfirmed_defers_finalize_to_poller(self):
        """失败 receipt 未达确认数时不能立即终局：reorg 回滚会造成 nonce 永久缺口。"""
        chain = make_evm_chain(code=ChainCode.Ethereum)
        block = 100
        # 链头未越过确认深度：block 尚未确认。
        chain.latest_block_number = block + chain.confirm_block_count - 1
        base_task, tx_task = self._make_recover_task(
            chain=chain, receipt_status=0, block_number=block
        )

        tx_task.broadcast()

        base_task.refresh_from_db()
        # 转 SUBMITTED 脱离 QUEUED 广播路径，但不立即 FAILED，交由 poller 确认后收口。
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_recover_status_zero_confirmed_finalizes_failed(self):
        """失败 receipt 达到确认数后才终局为 FAILED，与成功路径对称。"""
        chain = make_evm_chain(code=ChainCode.Ethereum)
        block = 100
        chain.latest_block_number = block + chain.confirm_block_count
        base_task, tx_task = self._make_recover_task(
            chain=chain, receipt_status=0, block_number=block
        )

        tx_task.broadcast()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.FAILED)

    def test_queued_recovery_does_not_finalize_noncanonical_receipt(self):
        """孤块 receipt 只能证明交易曾广播，不能作为成功或失败终局证据。"""
        chain = make_evm_chain(code=ChainCode.Ethereum)
        block = 100
        chain.latest_block_number = block + chain.confirm_block_count
        base_task, tx_task = self._make_recover_task(
            chain=chain, receipt_status=1, block_number=block
        )
        chain.w3.eth.get_block.return_value = {"hash": "0x" + "88" * 32}

        with patch(
            "evm.poller.EvmTaskPoller.process_succeeded_receipt"
        ) as process_mock:
            tx_task.broadcast()

        process_mock.assert_not_called()
        chain.w3.eth.send_raw_transaction.assert_not_called()
        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_queued_recovery_canonical_rpc_error_keeps_submitted(self):
        """无法读取 canonical block 时不终局，等待 SUBMITTED poller 重试。"""
        chain = make_evm_chain(code=ChainCode.Ethereum)
        block = 100
        chain.latest_block_number = block + chain.confirm_block_count
        base_task, tx_task = self._make_recover_task(
            chain=chain, receipt_status=0, block_number=block
        )
        chain.w3.eth.get_block.side_effect = RuntimeError("rpc unavailable")

        with self.assertRaisesMessage(RuntimeError, "rpc unavailable"):
            tx_task.broadcast()

        chain.w3.eth.send_raw_transaction.assert_not_called()
        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_receipt_lookup_skips_orphan_and_finds_canonical_historical_hash(self):
        """新 hash 的孤块 receipt 不得遮蔽更早 hash 的 canonical receipt。"""
        from evm.poller import EvmTaskPoller

        chain = make_evm_chain(code=ChainCode.Ethereum)
        chain.latest_block_number = 200
        base_task, tx_task = self._make_recover_task(
            chain=chain, receipt_status=1, block_number=100
        )
        historical_hash = "0x" + "8" * 64
        TxHash.objects.create(
            tx_task=base_task,
            chain=chain,
            hash=historical_hash,
            version=1,
        )
        orphan_hash = base_task.tx_hash
        receipts = {
            orphan_hash: {
                "status": 1,
                "blockNumber": 100,
                "blockHash": "0x" + "aa" * 32,
            },
            historical_hash: {
                "status": 0,
                "blockNumber": 101,
                "blockHash": "0x" + "bb" * 32,
            },
        }
        chain.w3.eth.get_transaction_receipt.side_effect = receipts.__getitem__
        chain.w3.eth.get_block.side_effect = lambda number: {
            "hash": "0x" + ("cc" if number == 100 else "bb") * 32
        }

        loaded = (
            EvmTxTask.objects.select_related("base_task")
            .prefetch_related("base_task__tx_hashes")
            .get(pk=tx_task.pk)
        )
        loaded.chain = chain
        with self.assertNumQueries(0):
            status, tx_hash, receipt, observed = (
                EvmTaskPoller._find_receipt_across_hashes(evm_task=loaded)
            )

        self.assertEqual(status, TxCheckStatus.FAILED)
        self.assertEqual(tx_hash, historical_hash)
        self.assertEqual(receipt, receipts[historical_hash])
        self.assertTrue(observed)

    def test_poll_chain_queries_receipts_through_given_chain(self):
        """轮询每条在途任务都复用传入的链实例，不再逐条懒加载出新的 Chain/Web3。"""
        from evm.poller import EvmTaskPoller

        chain = make_evm_chain(code=ChainCode.Ethereum)
        base_task, tx_task = self._make_recover_task(
            chain=chain, receipt_status=1, block_number=100
        )
        TxTask.objects.filter(pk=base_task.pk).update(status=TxTaskStatus.SUBMITTED)
        EvmTxTask.objects.filter(pk=tx_task.pk).update(
            last_attempt_at=timezone.now() - timedelta(seconds=60)
        )
        # 链高不足确认数：查到 receipt 后只等待，不进入收口。
        chain.latest_block_number = 100

        EvmTaskPoller.poll_chain(chain=chain)

        chain.w3.eth.get_transaction_receipt.assert_called_once_with(base_task.tx_hash)

    def test_poll_chain_stops_between_tasks_once_deadline_passed(self):
        """预算只在任务之间检查：截止时刻已过也先处理最低 nonce，其余留给下一轮。"""
        from evm.poller import EvmTaskPoller

        chain = make_evm_chain(code=ChainCode.Ethereum)
        base_task, tx_task = self._make_recover_task(
            chain=chain, receipt_status=1, block_number=100
        )
        higher_base = TxTask.objects.create(
            chain=chain,
            sender=tx_task.sender,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash="0x" + "8" * 64,
            status=TxTaskStatus.SUBMITTED,
        )
        EvmTxTask.objects.create(
            base_task=higher_base,
            sender=tx_task.sender,
            chain=chain,
            nonce=1,
            to=tx_task.to,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )
        TxTask.objects.filter(pk=base_task.pk).update(status=TxTaskStatus.SUBMITTED)
        EvmTxTask.objects.filter(sender=tx_task.sender, chain=chain).update(
            last_attempt_at=timezone.now() - timedelta(seconds=60)
        )
        chain.latest_block_number = 100

        EvmTaskPoller.poll_chain(chain=chain, deadline=time.monotonic() - 1)

        chain.w3.eth.get_transaction_receipt.assert_called_once_with(base_task.tx_hash)

    def test_nonce_too_low_checks_existing_hash_before_reraising(self):
        """nonce too low 时若历史 hash 已有 receipt，应自动恢复而不是继续卡 QUEUED。"""
        chain = make_evm_chain(code=ChainCode.Anvil)
        addr = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=1,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000111"
            ),
        )
        tx_hash = "0x" + "6" * 64
        receipt = {"status": 1, "blockNumber": 100, "logs": []}
        get_receipt_mock = Mock(
            side_effect=[TransactionNotFound(tx_hash), receipt],
        )
        send_raw_mock = Mock(side_effect=RuntimeError("nonce too low"))
        chain.__dict__["w3"] = SimpleNamespace(
            eth=SimpleNamespace(
                gas_price=1,
                get_transaction_receipt=get_receipt_mock,
                get_balance=Mock(return_value=10**19),
                estimate_gas=Mock(return_value=21_000),
                send_raw_transaction=send_raw_mock,
            )
        )
        recipient = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000112"
        )
        base_task = TxTask.objects.create(
            chain=chain,
            sender=addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash=tx_hash,
            status=TxTaskStatus.QUEUED,
        )
        TxHash.objects.create(
            tx_task=base_task,
            chain=chain,
            hash=tx_hash,
            version=0,
        )
        tx_task = EvmTxTask.objects.create(
            base_task=base_task,
            sender=addr,
            chain=chain,
            nonce=0,
            to=recipient,
            value=0,
            gas=21_000,
            data="0xdeadbeef",
            gas_price=1,
            signed_payload="0x7261772d6279746573",
        )

        with patch(
            "evm.poller.EvmTaskPoller.process_succeeded_receipt"
        ) as process_mock:
            tx_task.broadcast()

        send_raw_mock.assert_called_once()
        process_mock.assert_called_once()
        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)
