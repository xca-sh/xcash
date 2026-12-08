import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.db.models.deletion import ProtectedError
from django.test import SimpleTestCase
from django.test import TestCase
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory
from web3 import Web3

from chains.constants import ChainCode
from chains.constants import ChainType
from chains.models import Address
from chains.models import AddressUsage
from chains.models import Chain
from chains.models import Transfer
from chains.models import TransferStatus
from chains.models import TransferType
from chains.models import VaultSlot
from chains.models import VaultSlotCollectSchedule
from chains.models import VaultSlotUsage
from chains.models import Wallet
from chains.tests_fixtures import make_evm_chain
from common.consts import APPID_HEADER
from common.error_codes import ErrorCode
from common.saas_callback import CallbackEvent
from common.saas_callback import SaasCallback
from currencies.models import Crypto
from currencies.models import CryptoOnChain
from deposits.exceptions import DepositStatusError
from deposits.models import Deposit
from deposits.service import DepositService
from deposits.viewsets import wait_deposit_address_deployed
from evm.models import EvmTxTask
from projects.models import Customer
from projects.models import Project
from webhooks.models import WebhookEvent


class DepositServiceCoreTests(TestCase):
    """Deposit 不再维护独立状态机，确认状态完全取自其 Transfer。"""

    def test_webhook_payload_handles_null_customer(self):
        transfer = SimpleNamespace(
            chain=SimpleNamespace(code="ethereum"),
            block=100,
            block_hash="0x" + "aa" * 32,
            hash="0x" + "a" * 64,
            crypto=SimpleNamespace(symbol="USDT"),
            amount=Decimal("1.5"),
        )
        fake_deposit = SimpleNamespace(
            sys_no="DXC-test",
            customer=None,
            transfer=transfer,
            transfer_id=None,
            confirmed=False,
        )

        payload = DepositService.build_webhook_payload(fake_deposit)

        self.assertIsNone(payload["data"]["uid"])
        self.assertEqual(payload["data"]["sys_no"], "DXC-test")
        self.assertEqual(payload["data"]["chain"], "ethereum")


class DepositCreationTests(TestCase):
    def test_inactive_crypto_transfer_still_matches_deposit(self):
        # 停用币的链上入账事实不能丢：仍归类为 Deposit 类型，
        # 停用只影响新地址申请与商户 webhook 通知。
        context = create_deposit_context()
        Crypto.objects.filter(pk=context.transfer.crypto.pk).update(active=False)
        context.transfer.crypto.refresh_from_db()

        created = DepositService.try_match_deposit_transfer(context.transfer)

        self.assertTrue(created)
        context.transfer.refresh_from_db()
        self.assertEqual(context.transfer.type, TransferType.Deposit)

    @patch("deposits.service.send_saas_callback")
    @patch("deposits.service.WebhookService.create_event")
    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_inactive_crypto_confirmed_deposit_books_without_merchant_webhook(
        self, schedule_collect, create_event_mock, send_saas_callback_mock
    ):
        # 停用币的已确认充值：建 Deposit 记账、照发 SaaS 计费回调，
        # 但跳过商户 webhook（商户侧该币已下架）。
        context = create_deposit_context()
        Crypto.objects.filter(pk=context.transfer.crypto.pk).update(active=False)
        context.transfer.crypto.refresh_from_db()

        deposit = DepositService.create_confirmed_deposit(context.transfer)

        self.assertIsNotNone(deposit)
        self.assertTrue(Deposit.objects.filter(transfer=context.transfer).exists())
        create_event_mock.assert_not_called()
        send_saas_callback_mock.assert_called_once()

    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_try_match_deposit_transfer_does_not_create_deposit_or_schedule_collect(
        self, schedule_collect
    ):
        context = create_deposit_context()

        created = DepositService.try_match_deposit_transfer(context.transfer)

        self.assertTrue(created)
        self.assertFalse(Deposit.objects.filter(transfer=context.transfer).exists())
        schedule_collect.assert_not_called()

    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_initialize_deposit_does_not_schedule_collect(self, schedule_collect):
        context = create_deposit_context()
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
        )

        DepositService.initialize_deposit(deposit)

        schedule_collect.assert_not_called()

    def test_try_match_deposit_transfer_matches_tron_vault_slot(self):
        context = create_tron_deposit_context()

        created = DepositService.try_match_deposit_transfer(context.transfer)

        self.assertTrue(created)
        self.assertFalse(Deposit.objects.filter(transfer=context.transfer).exists())
        context.transfer.refresh_from_db()
        self.assertEqual(context.transfer.type, TransferType.Deposit)

    def test_deposit_protects_confirmed_transfer_from_physical_delete(self):
        context = create_deposit_context()
        Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
        )

        with self.assertRaises(ProtectedError):
            context.transfer.delete()

        self.assertTrue(Transfer.objects.filter(pk=context.transfer.pk).exists())


class DepositAddressDebugWaitTests(SimpleTestCase):
    @patch("deposits.viewsets.time.sleep", return_value=None)
    def test_wait_deposit_address_deployed_polls_until_code_exists(self, sleep_mock):
        get_code = SimpleNamespace(side_effects=[b"", b"", b"\x01"])

        def fake_get_code(address):
            get_code.address = address
            return get_code.side_effects.pop(0)

        chain = SimpleNamespace(
            w3=SimpleNamespace(eth=SimpleNamespace(get_code=fake_get_code))
        )
        address = "0x0000000000000000000000000000000000000001"

        wait_deposit_address_deployed(chain=chain, address=address)

        self.assertEqual(get_code.address, address)
        self.assertEqual(sleep_mock.call_count, 2)


class DepositNotificationTests(TestCase):
    @patch("deposits.service.send_saas_callback")
    @patch("deposits.service.WebhookService.create_event")
    @patch.object(DepositService, "schedule_collect_for_completed_deposit")
    def test_create_confirmed_deposit_creates_deposit_and_schedules_collect(
        self, schedule_collect, create_event_mock, send_saas_callback_mock
    ):
        context = create_deposit_context()

        deposit = DepositService.create_confirmed_deposit(context.transfer)

        self.assertIsNotNone(deposit)
        self.assertEqual(deposit.customer, context.customer)
        schedule_collect.assert_called_once_with(deposit)
        create_event_mock.assert_called_once()
        send_saas_callback_mock.assert_called_once()

    @patch("deposits.service.send_saas_callback")
    @patch("deposits.service.WebhookService.create_event")
    @patch.object(DepositService, "schedule_collect_for_completed_deposit")
    def test_confirm_deposit_skips_merchant_webhook_when_project_webhook_blank(
        self, schedule_collect, create_event_mock, send_saas_callback_mock
    ):
        context = create_deposit_context()
        Project.objects.filter(pk=context.customer.project_id).update(webhook="")
        context.customer.project.refresh_from_db()

        deposit = DepositService.create_confirmed_deposit(context.transfer)

        self.assertIsNotNone(deposit)
        schedule_collect.assert_called_once_with(deposit)
        create_event_mock.assert_not_called()
        send_saas_callback_mock.assert_called_once()

    @patch("deposits.service.send_saas_callback")
    @patch("deposits.service.WebhookService.create_event")
    @patch.object(
        DepositService,
        "schedule_collect_for_completed_deposit",
        side_effect=RuntimeError("collect failed"),
    )
    def test_confirm_deposit_still_notifies_when_collect_schedule_fails(
        self, schedule_collect, create_event_mock, send_saas_callback_mock
    ):
        context = create_deposit_context()
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
            worth=Decimal("1"),
        )

        DepositService.confirm_deposit(deposit)

        # 归集调度失败不应影响确认状态（取自 Transfer）与后续通知/回调。
        self.assertTrue(deposit.confirmed)
        schedule_collect.assert_called_once_with(deposit)
        create_event_mock.assert_called_once()
        send_saas_callback_mock.assert_called_once()

    def make_confirming_deposit_transfer(self):
        context = create_deposit_context(confirmed=False)
        Transfer.objects.filter(pk=context.transfer.pk).update(
            type=TransferType.Deposit
        )
        return context, Transfer.objects.get(pk=context.transfer.pk)

    @patch("deposits.service.send_saas_callback")
    @patch(
        "deposits.service.WebhookService.create_event",
        side_effect=RuntimeError("webhook store down"),
    )
    def test_webhook_creation_failure_rolls_back_transfer_confirm(
        self, create_event_mock, send_saas_callback_mock
    ):
        # webhook 事件建不出来时不能静默入账：整个确认事务回滚，交给确认任务重试，
        # 否则商户永远收不到这笔已入账充值的通知。
        _context, transfer = self.make_confirming_deposit_transfer()

        with self.assertRaises(RuntimeError):
            transfer.confirm()

        transfer.refresh_from_db()
        self.assertEqual(transfer.status, TransferStatus.CONFIRMING)
        self.assertFalse(Deposit.objects.filter(transfer=transfer).exists())
        send_saas_callback_mock.assert_not_called()

    @patch("deposits.service.send_saas_callback")
    def test_collect_schedule_db_error_does_not_break_deposit_confirm(
        self, send_saas_callback_mock
    ):
        # 归集调度中的 DB 异常会让当前事务进入 aborted 状态；调度套了保存点，
        # 入账与 webhook 事件创建仍须照常完成。
        context, transfer = self.make_confirming_deposit_transfer()

        def failing_db_schedule(_deposit):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        with patch.object(
            DepositService,
            "schedule_collect_for_completed_deposit",
            side_effect=failing_db_schedule,
        ):
            transfer.confirm()

        transfer.refresh_from_db()
        self.assertEqual(transfer.status, TransferStatus.CONFIRMED)
        self.assertTrue(Deposit.objects.filter(transfer=transfer).exists())
        self.assertTrue(WebhookEvent.objects.filter(project=context.project).exists())
        send_saas_callback_mock.assert_called_once()

    @patch("deposits.service.send_saas_callback")
    @patch("deposits.service.WebhookService.create_event")
    def test_confirm_deposit_schedules_collect_for_native(
        self, create_event_mock, send_saas_callback_mock
    ):
        context = create_deposit_context(native=True)
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
            worth=Decimal("1"),
        )

        DepositService.confirm_deposit(deposit)

        self.assertFalse(EvmTxTask.objects.exists())
        schedule = VaultSlotCollectSchedule.objects.get()
        self.assertEqual(schedule.chain, context.chain)
        self.assertEqual(schedule.vault_slot, context.slot)
        self.assertEqual(schedule.crypto, context.chain.native_coin)

    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_schedule_collect_for_completed_deposit_calls_collect_for_erc20(
        self, schedule_collect
    ):
        context = create_deposit_context()
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
        )

        scheduled = DepositService.schedule_collect_for_completed_deposit(deposit)

        self.assertTrue(scheduled)
        schedule_collect.assert_called_once_with(deposit.pk)

    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_schedule_collect_for_completed_deposit_allows_evm_native(
        self, schedule_collect
    ):
        context = create_deposit_context(native=True)
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
        )

        scheduled = DepositService.schedule_collect_for_completed_deposit(deposit)

        self.assertTrue(scheduled)
        schedule_collect.assert_called_once_with(deposit.pk)

    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_schedule_collect_for_completed_deposit_allows_tron_native(
        self, schedule_collect
    ):
        context = create_tron_deposit_context(native=True)
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
        )

        scheduled = DepositService.schedule_collect_for_completed_deposit(deposit)

        self.assertTrue(scheduled)
        schedule_collect.assert_called_once_with(deposit.pk)

    @patch("deposits.service.send_saas_callback")
    @patch("deposits.service.WebhookService.create_event")
    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_confirm_deposit_dispatches_tron_collect_scheduler(
        self,
        schedule_collect,
        create_event_mock,
        send_saas_callback_mock,
    ):
        context = create_tron_deposit_context()
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
            worth=Decimal("1"),
        )

        DepositService.confirm_deposit(deposit)

        schedule_collect.assert_called_once_with(deposit.pk)
        create_event_mock.assert_called_once()
        send_saas_callback_mock.assert_called_once()

    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_schedule_collect_for_completed_deposit_rejects_unconfirmed(
        self, schedule_collect
    ):
        context = create_deposit_context(confirmed=False)
        deposit = Deposit.objects.create(
            customer=context.customer,
            transfer=context.transfer,
        )

        with self.assertRaises(DepositStatusError):
            DepositService.schedule_collect_for_completed_deposit(deposit)

        schedule_collect.assert_not_called()

    @patch("deposits.service.send_saas_callback")
    @patch("deposits.service.WebhookService.create_event")
    @patch.object(DepositService, "schedule_collect_for_deposit")
    def test_confirm_deposit_emits_completed_webhook(
        self, schedule_collect, create_event_mock, send_saas_callback_mock
    ):
        project = Project.objects.create(
            name="DemoConfirm",
            webhook="https://merchant.example.com/webhook",
        )
        customer = Customer.objects.create(project=project, uid="customer-confirm")
        chain = Chain.objects.create(
            code=ChainCode.Ethereum,
            rpc="",
            active=False,
        )
        Chain.objects.filter(pk=chain.pk).update(
            rpc="http://evm.invalid",
            active=True,
        )
        chain.refresh_from_db()
        crypto = Crypto.objects.create(
            name="Tether Confirm",
            symbol="USDTC",
            coingecko_id="tether-confirm",
        )
        transfer = Transfer.objects.create(
            chain=chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash="0x" + "4" * 64,
            crypto=crypto,
            from_address="0x0000000000000000000000000000000000000002",
            to_address="0x0000000000000000000000000000000000000011",
            value="1",
            amount=Decimal("1"),
            timestamp=1,
            datetime=timezone.now(),
            status=TransferStatus.CONFIRMED,
            type=TransferType.Deposit,
        )
        deposit = Deposit.objects.create(
            customer=customer,
            transfer=transfer,
            worth=Decimal("1"),
        )

        DepositService.confirm_deposit(deposit)

        create_event_mock.assert_called_once()
        payload = create_event_mock.call_args.kwargs["payload"]
        self.assertEqual(payload["type"], "deposit")
        self.assertEqual(payload["data"]["sys_no"], deposit.sys_no)
        self.assertEqual(payload["data"]["uid"], customer.uid)
        self.assertTrue(payload["data"]["confirmed"])
        send_saas_callback_mock.assert_called_once_with(
            SaasCallback(
                event=CallbackEvent.DEPOSIT_CONFIRMED,
                appid=project.appid,
                sys_no=deposit.sys_no,
                worth="1.000000",
                currency=crypto.symbol,
            )
        )


def create_deposit_context(*, native: bool = False, confirmed: bool = True):
    wallet = Wallet.objects.create()
    project = Project.objects.create(
        name="DepositTestProject",
        webhook="https://merchant.example.com/webhook",
    )
    customer = Customer.objects.create(project=project, uid="deposit-test-customer")
    vault = Address.objects.create(
        wallet=wallet,
        chain_type=ChainType.EVM,
        usage=AddressUsage.HotWallet,
        bip44_account=Wallet.get_bip44_account(AddressUsage.HotWallet),
        address_index=0,
        address=Web3.to_checksum_address("0x0000000000000000000000000000000000000d01"),
    )
    chain = Chain.objects.create(
        code=ChainCode.Ethereum,
        rpc="",
        active=False,
    )
    Chain.objects.filter(pk=chain.pk).update(
        rpc="http://evm.invalid",
        active=True,
    )
    chain.refresh_from_db()
    native_coin = chain.native_coin
    crypto = native_coin
    if not native:
        crypto = Crypto.objects.create(
            name="Deposit Test Token",
            symbol="DTT",
            coingecko_id="deposit-test-token",
        )
        CryptoOnChain.objects.create(
            crypto=crypto,
            chain=chain,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000e20"
            ),
            decimals=6,
        )
    slot = VaultSlot.objects.create(
        customer=customer,
        chain=chain,
        usage=VaultSlotUsage.DEPOSIT,
        address=Web3.to_checksum_address("0x0000000000000000000000000000000000000a11"),
        salt=b"\x11" * 32,
    )
    transfer = Transfer.objects.create(
        chain=chain,
        block=1,
        block_hash="0x" + "aa" * 32,
        hash="0x" + ("1" if native else "2") * 64,
        crypto=crypto,
        from_address="0x0000000000000000000000000000000000000002",
        to_address=Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000a11"
        ),
        value="1",
        amount=Decimal("1"),
        timestamp=1,
        datetime=timezone.now(),
        status=(TransferStatus.CONFIRMED if confirmed else TransferStatus.CONFIRMING),
    )
    return SimpleNamespace(
        wallet=wallet,
        project=project,
        customer=customer,
        vault=vault,
        chain=chain,
        crypto=crypto,
        transfer=transfer,
        slot=slot,
    )


def create_tron_deposit_context(*, native=False):
    wallet = Wallet.objects.create()
    project = Project.objects.create(
        name="TronDepositTestProject",
        webhook="https://merchant.example.com/webhook",
    )
    customer = Customer.objects.create(project=project, uid="tron-deposit-customer")
    chain = Chain.objects.create(
        code=ChainCode.Tron,
        rpc="",
        tron_api_key="tron-key",
        active=True,
    )
    if native:
        crypto = chain.native_coin
    else:
        crypto = Crypto.objects.create(
            name="Tron Deposit USDT",
            symbol="USDT",
            coingecko_id="tron-deposit-usdt",
        )
        CryptoOnChain.objects.create(
            crypto=crypto,
            chain=chain,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )
    slot_address = "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
    VaultSlot.objects.create(
        customer=customer,
        chain=chain,
        usage=VaultSlotUsage.DEPOSIT,
        address=slot_address,
        salt=b"\x22" * 32,
    )
    transfer = Transfer.objects.create(
        chain=chain,
        block=1,
        block_hash="b" * 64,
        hash=("4" if native else "3") * 64,
        crypto=crypto,
        from_address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        to_address=slot_address,
        value="1000000",
        amount=Decimal("1"),
        timestamp=1,
        datetime=timezone.now(),
        status=TransferStatus.CONFIRMED,
    )
    return SimpleNamespace(
        wallet=wallet,
        project=project,
        customer=customer,
        chain=chain,
        crypto=crypto,
        transfer=transfer,
    )


class DepositPublicRouteSurfaceTests(SimpleTestCase):
    def test_deposit_router_does_not_expose_record_query_actions(self):
        from config.api_v1 import router

        route_names = {url.name for url in router.urls if url.name}

        self.assertIn("deposit-address", route_names)
        self.assertNotIn("deposit-list", route_names)
        self.assertNotIn("deposit-detail", route_names)


class DepositAddressTestnetGateTests(TestCase):
    """充币地址门控：项目 is_test 与链 is_testnet 必须一致，否则拒绝。"""

    def test_address_rejects_chain_mismatching_project_is_test(self):
        from rest_framework.permissions import AllowAny
        from rest_framework.test import APIRequestFactory

        from common.consts import APPID_HEADER
        from common.error_codes import ErrorCode
        from deposits.viewsets import DepositViewSet

        # 测试项目 + 主网链（is_testnet=False）→ 不匹配，应被拒。
        project = Project.objects.create(name="Gate Deposit Project", is_test=True)
        make_evm_chain(code=ChainCode.Ethereum)

        factory = APIRequestFactory()
        header_key = "HTTP_" + APPID_HEADER.upper().replace("-", "_")
        request = factory.get(
            "/deposit/address",
            {"uid": "u1", "chain": ChainCode.Ethereum, "crypto": "USDT"},
            **{header_key: project.appid},
        )

        # address action 在生产即 AllowAny；as_view() 直调不会套用 action 级权限，
        # 故在类级别对齐为 AllowAny，避免被默认 IsAuthenticated 在到达门控前拦下。
        with (
            patch.object(DepositViewSet, "permission_classes", [AllowAny]),
            patch("deposits.viewsets.check_saas_permission", return_value=None),
        ):
            response = DepositViewSet.as_view({"get": "address"})(request)

        self.assertEqual(response.status_code, ErrorCode.INVALID_CHAIN.status)
        self.assertEqual(response.data["code"], ErrorCode.INVALID_CHAIN.code)


class DepositAddressValidationTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.header_key = "HTTP_" + APPID_HEADER.upper().replace("-", "_")

    def call_address(self, *, project, chain, crypto):
        from rest_framework.permissions import AllowAny

        from deposits.viewsets import DepositViewSet

        request = self.factory.get(
            "/deposit/address",
            {"uid": "deposit-user", "chain": chain.code, "crypto": crypto.symbol},
            **{self.header_key: project.appid},
        )
        with (
            patch.object(DepositViewSet, "permission_classes", [AllowAny]),
            patch("deposits.viewsets.check_saas_permission", return_value=None),
        ):
            return DepositViewSet.as_view({"get": "address"})(request)

    def test_address_rejects_inactive_crypto_on_chain(self):
        project = Project.objects.create(
            name="Inactive Mapping Deposit Project",
            evm_vault=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000a01"
            ),
        )
        chain = make_evm_chain(code=ChainCode.Ethereum)
        crypto = Crypto.objects.create(
            name="Inactive Mapping Token",
            symbol="IMT",
            coingecko_id="inactive-mapping-token",
        )
        CryptoOnChain.objects.create(
            crypto=crypto,
            chain=chain,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000e21"
            ),
            decimals=6,
            active=False,
        )

        with patch("deposits.service.ensure_deposit_address") as ensure_address:
            response = self.call_address(project=project, chain=chain, crypto=crypto)

        self.assertEqual(
            response.status_code, ErrorCode.CHAIN_CRYPTO_NOT_SUPPORT.status
        )
        self.assertEqual(response.data["code"], ErrorCode.CHAIN_CRYPTO_NOT_SUPPORT.code)
        ensure_address.assert_not_called()

    def test_address_returns_4001_when_vault_not_configured(self):
        project = Project.objects.create(name="Missing Vault Deposit Project")
        chain = make_evm_chain(code=ChainCode.Ethereum)
        crypto = chain.native_coin

        response = self.call_address(project=project, chain=chain, crypto=crypto)

        self.assertEqual(
            response.status_code, ErrorCode.RECIPIENT_NOT_CONFIGURED.status
        )
        self.assertEqual(response.data["code"], ErrorCode.RECIPIENT_NOT_CONFIGURED.code)


@override_settings(IS_SAAS=True)
class DepositCustomerLimitTests(TestCase):
    def setUp(self):
        from common.permission_check import _cache_key

        self.cache_key = _cache_key
        self.project = Project.objects.create(
            name="Deposit Customer Limit",
            evm_vault=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000c01"
            ),
        )
        self.chain = make_evm_chain(code=ChainCode.Ethereum)
        self.crypto = self.chain.native_coin
        CryptoOnChain.objects.update_or_create(
            crypto=self.crypto,
            chain=self.chain,
            defaults={"address": "", "decimals": 18, "active": True},
        )
        self.factory = APIRequestFactory()
        self.header_key = "HTTP_" + APPID_HEADER.upper().replace("-", "_")

    def tearDown(self):
        cache.clear()

    def set_permission(self, payload):
        payload.setdefault("frozen", False)
        payload.setdefault("_fetched_at", time.time())
        cache.set(self.cache_key(self.project.appid), payload, None)

    def call_address(self, uid):
        from rest_framework.permissions import AllowAny

        from deposits.viewsets import DepositViewSet

        request = self.factory.get(
            "/deposit/address",
            {
                "uid": uid,
                "chain": self.chain.code,
                "crypto": self.crypto.symbol,
            },
            **{self.header_key: self.project.appid},
        )
        with (
            patch.object(DepositViewSet, "permission_classes", [AllowAny]),
            patch(
                "deposits.service.ChainProductCapabilityService.supports_deposit_address",
                return_value=True,
            ),
            patch(
                "deposits.service.ensure_deposit_address",
                return_value="0x000000000000000000000000000000000000dEaD",
            ),
        ):
            return DepositViewSet.as_view({"get": "address"})(request)

    def test_rejects_native_address_when_predeploy_not_enabled(self):
        # 累计充值未达门槛：不发需要平台代付部署 gas 的原生币地址（拒绝发生在建 Customer 之前）
        self.set_permission({"predeploy": False})

        response = self.call_address("new-user")

        self.assertEqual(
            response.status_code, ErrorCode.NATIVE_RECEIVING_NOT_ENABLED.status
        )
        self.assertEqual(
            response.data["code"], ErrorCode.NATIVE_RECEIVING_NOT_ENABLED.code
        )

    def test_returns_already_deployed_native_address_when_predeploy_not_enabled(self):
        # 该 uid 在此链的合约已部署，返回地址不再花 gas，照常放行
        customer = Customer.objects.create(project=self.project, uid="old-user")
        VaultSlot.objects.create(
            chain=self.chain,
            usage=VaultSlotUsage.DEPOSIT,
            project=self.project,
            customer=customer,
            address=Web3.to_checksum_address("0x" + "d1" * 20),
            salt=b"d" * 32,
            is_deployed=True,
        )
        self.set_permission({"predeploy": False})

        response = self.call_address("old-user")

        self.assertEqual(response.status_code, 200, response.data)

    def test_allows_native_address_when_predeploy_enabled(self):
        self.set_permission({"predeploy": True})

        response = self.call_address("paid-user")

        self.assertEqual(response.status_code, 200, response.data)

    def test_allows_new_customer_below_limit(self):
        self.set_permission({"max_deposit_customers": 1})

        response = self.call_address("new-user")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(
            Customer.objects.filter(project=self.project, uid="new-user").exists()
        )

    def test_rejects_new_customer_at_limit(self):
        Customer.objects.create(project=self.project, uid="existing")
        self.set_permission({"max_deposit_customers": 1})

        response = self.call_address("new-user")

        self.assertEqual(
            response.status_code,
            ErrorCode.DEPOSIT_CUSTOMER_LIMIT_REACHED.status,
            response.data,
        )
        self.assertEqual(
            response.data["code"], ErrorCode.DEPOSIT_CUSTOMER_LIMIT_REACHED.code
        )

    def test_zero_limit_rejects_first_customer(self):
        self.set_permission({"max_deposit_customers": 0})

        response = self.call_address("new-user")

        self.assertEqual(
            response.status_code,
            ErrorCode.DEPOSIT_CUSTOMER_LIMIT_REACHED.status,
            response.data,
        )

    def test_allows_existing_customer_at_limit(self):
        Customer.objects.create(project=self.project, uid="existing")
        self.set_permission({"max_deposit_customers": 1})

        response = self.call_address("existing")

        self.assertEqual(response.status_code, 200, response.data)

    def test_missing_limit_key_means_unlimited(self):
        Customer.objects.create(project=self.project, uid="existing")
        self.set_permission({})

        response = self.call_address("new-user")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(
            Customer.objects.filter(project=self.project, uid="new-user").exists()
        )
