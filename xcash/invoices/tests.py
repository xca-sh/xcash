import threading
import time
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.db import close_old_connections
from django.db import connection
from django.db import connections
from django.db import transaction as db_transaction
from django.test import TestCase
from django.test import TransactionTestCase
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory
from web3 import Web3

from chains.constants import TRON_VAULT_SLOT_CONTRACT_ADDRESSES
from chains.constants import ChainCode
from chains.constants import ChainType
from chains.constants import VaultSlotContractAddresses
from chains.models import Chain
from chains.models import Transfer
from chains.models import TransferStatus
from chains.models import TransferType
from chains.models import VaultSlot
from chains.models import VaultSlotUsage
from chains.registry import RecipientTransferCandidate
from chains.registry import chain_has_awaiting_payment
from chains.vault_slots import ensure_invoice_address
from common.error_codes import ErrorCode
from common.exceptions import APIError
from common.tests.job_helpers import queued_args
from common.throttles import InvoicePublicIPThrottle
from core.models import SYSTEM_SETTINGS_CACHE_KEY
from core.models import SystemSettings
from currencies.models import Crypto
from currencies.models import CryptoOnChain
from currencies.models import Fiat
from invoices.exceptions import InvoiceStatusError
from invoices.models import DifferRecipientAddress
from invoices.models import Invoice
from invoices.models import InvoiceProtocol
from invoices.models import InvoiceStatus
from invoices.serializers import InvoiceCreateSerializer
from invoices.service import MAX_WAITING_INVOICES_PER_PROJECT
from invoices.service import InvoiceService
from invoices.tasks import fallback_invoice_expired
from invoices.viewsets import INVOICE_PUBLIC_NON_WAITING_CACHE_TTL
from invoices.viewsets import INVOICE_PUBLIC_WAITING_CACHE_TTL
from invoices.viewsets import InvoiceViewSet
from invoices.viewsets import invoice_public_cache_key
from projects.models import InvoiceReceivingMode
from projects.models import Project
from users.models import User


def create_active_evm_test_chain(*, code=ChainCode.Ethereum) -> Chain:
    chain = Chain.objects.create(code=code, rpc="", active=False)
    Chain.objects.filter(pk=chain.pk).update(
        rpc="http://evm-chain.invalid",
        active=True,
    )
    chain.refresh_from_db()
    return chain


class InvoiceTestMixin:
    """共享的测试基础数据构造 mixin，避免各测试类重复创建 User/Project/Crypto/Chain 等。"""

    def setup_base_fixtures(
        self,
        *,
        username: str = "merchant",
        project_name: str = "TestProject",
        crypto_symbol: str = "USDT",
        chain_name: str = ChainCode.Ethereum,
    ):
        self.user = User.objects.create(username=username)
        self.project = Project.objects.create(
            name=project_name,
        )
        self.crypto = Crypto.objects.create(
            name=f"{crypto_symbol} Token",
            symbol=crypto_symbol,
            prices={"USD": "1"},
            coingecko_id=f"{crypto_symbol.lower()}-test",
        )
        self.chain = create_active_evm_test_chain(code=chain_name)
        Fiat.objects.get_or_create(code="USD")
        self.crypto_on_chain = CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000010"
            ),
            decimals=6,
        )

    def create_test_invoice(self, *, out_no: str = "test-order", **kwargs) -> Invoice:
        defaults = {
            "project": self.project,
            "out_no": out_no,
            "title": "Test invoice",
            "currency_id": "USD",
            "amount": Decimal("10"),
            "methods": {self.crypto.symbol: [self.chain.code]},
            "expires_at": timezone.now() + timedelta(minutes=10),
        }
        defaults.update(kwargs)
        return Invoice.objects.create(**defaults)


class InvoiceInitializationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="merchant")
        self.project = Project.objects.create(
            name="Demo",
        )
        self.eth = Crypto.objects.create(
            name="Ethereum",
            symbol="ETH",
            coingecko_id="ethereum",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.Ethereum)


class InvoicePaymentSelectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="merchant-payments")
        self.project = Project.objects.create(
            name="SlotProject",
            evm_vault=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000A1"
            ),
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        self.crypto = Crypto.objects.create(
            name="Tether USD",
            symbol="USDT",
            coingecko_id="tether-invoice-slots",
        )
        self.chain_a = create_active_evm_test_chain(code=ChainCode.Ethereum)
        self.chain_b = create_active_evm_test_chain(code=ChainCode.BSC)
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain_a,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000C1"
            ),
            decimals=6,
        )
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain_b,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000C2"
            ),
            decimals=6,
        )
        Fiat.objects.get_or_create(code="USD")

    def create_invoice(self, *, out_no: str = "payment-order", **kwargs) -> Invoice:
        defaults = {
            "project": self.project,
            "out_no": out_no,
            "title": "Slot invoice",
            "currency_id": "USD",
            "amount": Decimal("10"),
            "methods": {"USDT": [ChainCode.Ethereum, ChainCode.BSC]},
            "expires_at": timezone.now() + timedelta(minutes=10),
        }
        defaults.update(kwargs)
        return Invoice.objects.create(**defaults)

    def create_transfer(
        self, *, chain: Chain, pay_amount: Decimal, pay_address: str
    ) -> Transfer:
        now = timezone.now()
        return Transfer.objects.create(
            chain=chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash=f"0x{chain.chain_id:08x}{int(now.timestamp() * 1000000):056x}",
            crypto=self.crypto,
            from_address="0x00000000000000000000000000000000000000B1",
            to_address=pay_address,
            value=Decimal(pay_amount * Decimal("100000000")),
            amount=pay_amount,
            timestamp=int(now.timestamp()),
            datetime=now,
        )

    def test_select_method_response_uses_public_fields(self):
        invoice = self.create_invoice(out_no="select-public-fields")

        response = InvoiceViewSet.as_view({"post": "select_method"})(
            APIRequestFactory().post(
                f"/v1/invoice/{invoice.sys_no}/select-method",
                {"crypto": self.crypto.symbol, "chain": self.chain_a.code},
                format="json",
            ),
            sys_no=invoice.sys_no,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["sys_no"], invoice.sys_no)
        self.assertNotIn("appid", response.data)
        self.assertNotIn("out_no", response.data)
        self.assertNotIn("notify_url", response.data)

    def enable_differ_mode(self, *, address_suffix: str = "d01") -> str:
        self.project.evm_invoice_receiving_mode = InvoiceReceivingMode.Differ
        self.project.tron_invoice_receiving_mode = InvoiceReceivingMode.Differ
        self.project.save(
            update_fields=["evm_invoice_receiving_mode", "tron_invoice_receiving_mode"]
        )
        return self.add_differ_address(address_suffix=address_suffix)

    def add_differ_address(self, *, address_suffix: str, **kwargs) -> str:
        address = Web3.to_checksum_address(f"0x{int(address_suffix, 16):040x}")
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=address,
            **kwargs,
        )
        return address

    def test_select_method_wakes_scan_loop_of_selected_chain(self):
        # 付款人选定支付链后付款随时上链：唤醒该链扫描循环，空闲放慢中的链立即恢复正常周期。
        invoice = self.create_invoice(out_no="wake-on-select")

        with patch("invoices.models.notify_chain_awaiting_payment") as notify:
            invoice.select_method(self.crypto, self.chain_b)

        notify.assert_called_once_with(self.chain_b.pk)

    def test_awaiting_payment_counts_selected_unpaid_unexpired_invoices_only(self):
        invoice = self.create_invoice(out_no="awaiting-payment")
        # 尚未选择支付方式：账单还不属于任何链。
        self.assertFalse(chain_has_awaiting_payment(self.chain_a))

        invoice.select_method(self.crypto, self.chain_a)
        # 经 chains.registry 登记的判定生效，且只影响所选的链。
        self.assertTrue(chain_has_awaiting_payment(self.chain_a))
        self.assertFalse(chain_has_awaiting_payment(self.chain_b))

        # 已绑定转账进入确认阶段，由链侧「确认中的入账」判据接管。
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )
        Invoice.objects.filter(pk=invoice.pk).update(transfer=transfer)
        self.assertFalse(Invoice.has_awaiting_payment_on(self.chain_a))

        Invoice.objects.filter(pk=invoice.pk).update(
            transfer=None, expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertFalse(Invoice.has_awaiting_payment_on(self.chain_a))

    def test_select_method_replaces_current_payment(self):
        # 账单切换支付方式后，只保留当前支付指引，旧指引不再参与自动匹配。
        invoice = self.create_invoice()

        invoice.select_method(self.crypto, self.chain_a)
        first_pay_address = invoice.pay_address
        first_pay_amount = invoice.pay_amount
        invoice.select_method(self.crypto, self.chain_b)

        invoice.refresh_from_db()
        self.assertEqual(invoice.chain, self.chain_b)
        self.assertEqual(invoice.pay_address, first_pay_address)
        self.assertEqual(invoice.pay_amount, first_pay_amount)

    def test_select_method_lock_recheck_rejects_bound_invoice(self):
        # TOCTOU 防护：viewset 预检后账单可能被扫链绑定 Transfer；
        # select_method 锁内必须复核并拒绝，否则已收款账单的支付指引被覆盖，
        # webhook 报错币种、归集调度指向错误地址。
        invoice = self.create_invoice(out_no="lock-recheck-bound")
        invoice.select_method(self.crypto, self.chain_a)
        bound_chain_id = invoice.chain_id
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )
        Invoice.objects.filter(pk=invoice.pk).update(transfer=transfer)

        with self.assertRaises(InvoiceStatusError):
            invoice.select_method(self.crypto, self.chain_b)

        invoice.refresh_from_db()
        self.assertEqual(invoice.chain_id, bound_chain_id)
        self.assertEqual(invoice.transfer_id, transfer.pk)

    def test_select_method_lock_recheck_rejects_completed_invoice(self):
        # 绑定 + 确认（QUICK 模式毫秒级）可能整体发生在预检与拿锁之间，
        # COMPLETED 账单的支付指引同样不允许被涂改。
        invoice = self.create_invoice(out_no="lock-recheck-completed")
        invoice.select_method(self.crypto, self.chain_a)
        Invoice.objects.filter(pk=invoice.pk).update(status=InvoiceStatus.COMPLETED)

        with self.assertRaises(InvoiceStatusError):
            invoice.select_method(self.crypto, self.chain_b)

    def test_select_method_lock_recheck_rejects_expired_window(self):
        # expires_at 复查同样收口在行锁内，杜绝预检与拿锁之间跨过过期时刻。
        invoice = self.create_invoice(out_no="lock-recheck-expired")
        Invoice.objects.filter(pk=invoice.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )

        with self.assertRaises(InvoiceStatusError):
            invoice.select_method(self.crypto, self.chain_a)

    def test_bind_transfer_expires_public_cache(self):
        # 绑定链上付款可能发生在 EXPIRED 长 TTL 缓存期间，
        # 提交后必须失效公开详情缓存，让支付页立即看到 payment。
        invoice = self.create_invoice(out_no="bind-cache-expire")
        invoice.select_method(self.crypto, self.chain_a)
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )
        cache_key = invoice_public_cache_key(invoice.sys_no)
        cache.set(cache_key, {"status": InvoiceStatus.EXPIRED}, timeout=3600)

        with self.captureOnCommitCallbacks(execute=True):
            matched = InvoiceService.try_match_invoice(transfer)

        self.assertTrue(matched)
        self.assertIsNone(cache.get(cache_key))

    def test_try_match_invoice_rejects_previous_payment_after_switch(self):
        # 旧支付方式不再作为账单入口；用户切换后打到旧链/旧指引，不自动命中该账单。
        invoice = self.create_invoice(out_no="payment-match")

        invoice.select_method(self.crypto, self.chain_a)
        first_pay_address = invoice.pay_address
        first_pay_amount = invoice.pay_amount
        invoice.select_method(self.crypto, self.chain_b)

        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=first_pay_amount,
            pay_address=first_pay_address,
        )

        matched = InvoiceService.try_match_invoice(transfer)

        self.assertFalse(matched)
        invoice.refresh_from_db()
        transfer.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.WAITING)
        self.assertIsNone(invoice.transfer_id)
        self.assertNotEqual(transfer.type, TransferType.Invoice)

    def test_transfer_drop_clears_observed_invoice_binding(self):
        # Invoice 不再维护 CONFIRMING/drop 状态；回滚时删除 Transfer 即可通过
        # on_delete=SET_NULL 清理支付页观察绑定，支付指引继续保持原样。
        invoice = self.create_invoice(out_no="payment-drop")

        invoice.select_method(self.crypto, self.chain_a)
        pay_address = invoice.pay_address
        pay_amount = invoice.pay_amount
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=pay_amount,
            pay_address=pay_address,
        )
        InvoiceService.try_match_invoice(transfer)
        invoice.refresh_from_db()

        transfer.drop()

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.WAITING)
        self.assertIsNone(invoice.transfer_id)
        self.assertEqual(invoice.pay_address, pay_address)
        self.assertEqual(invoice.pay_amount, pay_amount)

    def test_select_method_skips_expired_waiting_payment_combo(self):
        # 回归：旧账单已过 expires_at 但状态仍是 WAITING 时，其 (pay_address, pay_amount)
        # 组合仍被 uniq_invoice_active_payment 约束锁定。支付分配必须把它视为已占用、
        # 跳到下一档金额，而不是当成空闲再次返回（那会触发约束冲突并陷入重试死循环）。
        first = self.create_invoice(out_no="expired-waiting-first")
        first.select_method(self.crypto, self.chain_a)
        first.refresh_from_db()
        first_combo = (first.pay_address, first.pay_amount)

        # 让 first 过期，但保持 WAITING（模拟过期任务尚未翻转的时间窗口）。
        Invoice.objects.filter(pk=first.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1),
        )

        second = self.create_invoice(out_no="expired-waiting-second")
        second.select_method(self.crypto, self.chain_a)
        second.refresh_from_db()
        second_combo = (second.pay_address, second.pay_amount)

        # second 必须拿到不同于 first 的组合；first 的过期 WAITING 组合不被复用。
        self.assertNotEqual(second_combo, first_combo)
        # first 的组合保持不变，未被 second 抢占。
        first.refresh_from_db()
        self.assertEqual((first.pay_address, first.pay_amount), first_combo)

    def test_active_payment_combo_is_globally_unique_across_projects(self):
        first = self.create_invoice(out_no="global-combo-first")
        first.select_method(self.crypto, self.chain_a)
        first.refresh_from_db()
        other_project = Project.objects.create(
            name="OtherSlotProject",
            evm_vault=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000A2"
            ),
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )

        with self.assertRaises(IntegrityError), db_transaction.atomic():
            Invoice.objects.create(
                project=other_project,
                out_no="global-combo-second",
                title="Other slot invoice",
                currency_id="USD",
                amount=Decimal("10"),
                methods={"USDT": [ChainCode.Ethereum]},
                crypto=self.crypto,
                chain=self.chain_a,
                pay_address=first.pay_address,
                pay_amount=first.pay_amount,
                expires_at=timezone.now() + timedelta(minutes=10),
            )

    def test_select_method_keeps_worth_based_on_invoice_fiat_amount(self):
        Fiat.objects.get_or_create(code="CNY")
        self.crypto.prices["CNY"] = "7"
        self.crypto.save(update_fields=["prices"])
        invoice = self.create_invoice(
            out_no="fiat-worth-after-select",
            currency_id="CNY",
            amount=Decimal("10"),
        )

        invoice.select_method(self.crypto, self.chain_a)

        invoice.refresh_from_db()
        self.assertEqual(invoice.pay_amount, Decimal("1.43"))
        self.assertEqual(invoice.worth, Decimal("1.428571"))

    @patch("invoices.service.WebhookService.create_event")
    def test_try_match_invoice_only_binds_transfer_without_webhook(
        self, create_event_mock
    ):
        # 观察到链上付款时只绑定 Transfer，webhook 必须等 Transfer.confirm() 后发送。
        invoice = self.create_invoice(out_no="payment-observed")
        Invoice.objects.filter(pk=invoice.pk).update(
            notify_url="https://merchant.example.com/invoice-observed"
        )
        invoice.refresh_from_db()
        invoice.select_method(self.crypto, self.chain_a)
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )
        matched = InvoiceService.try_match_invoice(transfer)
        self.assertTrue(matched)
        create_event_mock.assert_not_called()
        invoice.refresh_from_db()
        transfer.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.WAITING)
        self.assertEqual(invoice.transfer_id, transfer.pk)
        self.assertEqual(transfer.type, TransferType.Invoice)

    def test_select_method_allocates_evm_differ_payment(self):
        differ_address = self.enable_differ_mode()
        invoice = self.create_invoice(
            out_no="payment-differ",
            amount=Decimal("10.001"),
        )

        invoice.select_method(self.crypto, self.chain_a)

        invoice.refresh_from_db()
        self.assertEqual(invoice.pay_address, differ_address)
        self.assertEqual(invoice.pay_amount, Decimal("10.01"))
        self.assertFalse(VaultSlot.objects.filter(address=differ_address).exists())

    def test_differ_payment_increments_by_cent_when_combo_is_occupied(self):
        differ_address = self.enable_differ_mode()
        first = self.create_invoice(out_no="payment-differ-first")
        second = self.create_invoice(out_no="payment-differ-second")

        first.select_method(self.crypto, self.chain_a)
        second.select_method(self.crypto, self.chain_a)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.pay_address, differ_address)
        self.assertEqual(second.pay_address, differ_address)
        self.assertEqual(first.pay_amount, Decimal("10.00"))
        self.assertEqual(second.pay_amount, Decimal("10.01"))

    def test_differ_payment_spreads_across_addresses_before_adding_cents(self):
        # 先偏移后地址：同金额并发账单先按 sort_order 铺满所有启用地址且都按原价，
        # 地址全被占用后才回到第一个地址加 0.01 尾差。
        # 第三个地址最先创建（pk 最小），用于确认排序依据是 sort_order 而非 pk。
        third_address = self.enable_differ_mode(address_suffix="d03")
        DifferRecipientAddress.objects.filter(address=third_address).update(
            sort_order=3
        )
        first_address = self.add_differ_address(address_suffix="d01", sort_order=1)
        second_address = self.add_differ_address(address_suffix="d02", sort_order=2)
        invoices = [
            self.create_invoice(out_no=f"payment-differ-spread-{index}")
            for index in range(5)
        ]

        for invoice in invoices:
            invoice.select_method(self.crypto, self.chain_a)
            invoice.refresh_from_db()

        self.assertEqual(
            [(invoice.pay_address, invoice.pay_amount) for invoice in invoices],
            [
                (first_address, Decimal("10.00")),
                (second_address, Decimal("10.00")),
                (third_address, Decimal("10.00")),
                (first_address, Decimal("10.01")),
                (second_address, Decimal("10.01")),
            ],
        )

    def test_differ_payment_reuses_released_base_amount_before_cents(self):
        # 原价组合释放后，新账单优先回到原价，而不是沿用更高的尾差。
        first_address = self.enable_differ_mode(address_suffix="d01")
        second_address = self.add_differ_address(address_suffix="d02", sort_order=1)
        first = self.create_invoice(out_no="payment-differ-release-first")
        second = self.create_invoice(out_no="payment-differ-release-second")
        third = self.create_invoice(out_no="payment-differ-release-third")
        first.select_method(self.crypto, self.chain_a)
        second.select_method(self.crypto, self.chain_a)
        Invoice.objects.filter(pk=first.pk).update(status=InvoiceStatus.EXPIRED)

        third.select_method(self.crypto, self.chain_a)

        second.refresh_from_db()
        third.refresh_from_db()
        self.assertEqual(
            (second.pay_address, second.pay_amount), (second_address, Decimal("10.00"))
        )
        self.assertEqual(
            (third.pay_address, third.pay_amount), (first_address, Decimal("10.00"))
        )

    def test_differ_payment_skips_inactive_address(self):
        self.enable_differ_mode(address_suffix="d01")
        DifferRecipientAddress.objects.update(active=False)
        active_address = self.add_differ_address(address_suffix="d02", sort_order=1)
        first = self.create_invoice(out_no="payment-differ-inactive-first")
        second = self.create_invoice(out_no="payment-differ-inactive-second")

        first.select_method(self.crypto, self.chain_a)
        second.select_method(self.crypto, self.chain_a)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(
            (first.pay_address, first.pay_amount), (active_address, Decimal("10.00"))
        )
        self.assertEqual(
            (second.pay_address, second.pay_amount), (active_address, Decimal("10.01"))
        )

    def test_differ_payment_raises_when_all_combos_occupied(self):
        self.enable_differ_mode(address_suffix="d01")
        self.add_differ_address(address_suffix="d02", sort_order=1)
        invoices = [
            self.create_invoice(out_no=f"payment-differ-full-{index}")
            for index in range(5)
        ]

        with patch.object(Invoice, "DIFFER_MAX_OFFSET_STEPS", 2):
            for invoice in invoices[:4]:
                invoice.select_method(self.crypto, self.chain_a)
            with self.assertRaisesMessage(
                Invoice.InvoiceAllocationError, "钱包直收地址不足"
            ):
                invoices[4].select_method(self.crypto, self.chain_a)

    def test_differ_payment_raises_without_active_address(self):
        self.enable_differ_mode(address_suffix="d01")
        DifferRecipientAddress.objects.update(active=False)
        invoice = self.create_invoice(out_no="payment-differ-no-address")

        with self.assertRaisesMessage(
            Invoice.InvoiceAllocationError, "钱包直收地址不足"
        ):
            invoice._allocate_differ_payment(self.crypto, self.chain_a, Decimal("10"))

    def test_differ_payment_allows_other_chain_native_listed_as_token(self):
        # ETH 以 BEP20 上架 BSC 是合约币，靠 Transfer 事件即可在 EOA 上观测；
        # 不能因 Crypto.is_native 为真被当成「EVM 原生币不支持钱包直收」拒绝。
        address = self.enable_differ_mode(address_suffix="d01")
        eth, _ = Crypto.objects.update_or_create(
            symbol="ETH",
            defaults={
                "name": "ETH",
                "coingecko_id": "ethereum",
                "is_native": True,
                "prices": {"USD": "3000"},
            },
        )
        cache.delete("ETH_scale")
        CryptoOnChain.objects.create(
            crypto=eth,
            chain=self.chain_b,
            address=Web3.to_checksum_address(
                "0x2170ed0880ac9a755fd29b2688956bd959f933f8"
            ),
            decimals=18,
        )
        invoice = self.create_invoice(out_no="payment-differ-eth-on-bsc")

        pay_address, pay_amount = invoice._allocate_differ_payment(
            eth, self.chain_b, Decimal("0.05")
        )

        self.assertEqual((pay_address, pay_amount), (address, Decimal("0.05")))

    def test_differ_payment_steps_by_crypto_scale_for_high_price_token(self):
        # 高价币的尾差步进必须按币种报价精度（约 1 美分），不能按固定 0.01 个币：
        # WBTC 价格 10 万时 scale=-7，基准金额不被抬到 0.01 WBTC（≈$1000），
        # 被占用后只加 0.0000001 WBTC（$0.01）。
        address = self.enable_differ_mode(address_suffix="d01")
        wbtc = Crypto.objects.create(
            name="Wrapped BTC",
            symbol="WBTC-DIFFER",
            coingecko_id="wrapped-bitcoin-differ",
            prices={"USD": "100000"},
        )
        cache.delete(f"{wbtc.symbol}_scale")
        CryptoOnChain.objects.create(
            crypto=wbtc,
            chain=self.chain_a,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000C3"
            ),
            decimals=8,
        )
        first = self.create_invoice(out_no="payment-differ-wbtc-first")
        second = self.create_invoice(out_no="payment-differ-wbtc-second")

        first_combo = first._allocate_differ_payment(
            wbtc, self.chain_a, Decimal("0.0003100")
        )
        Invoice.objects.filter(pk=first.pk).update(
            crypto=wbtc,
            chain=self.chain_a,
            pay_address=first_combo[0],
            pay_amount=first_combo[1],
        )
        second_combo = second._allocate_differ_payment(
            wbtc, self.chain_a, Decimal("0.0003100")
        )

        self.assertEqual(first_combo, (address, Decimal("0.00031")))
        self.assertEqual(second_combo, (address, Decimal("0.0003101")))

    def test_differ_payment_rejects_evm_chain_native_coin(self):
        # 本链原生币（BSC 上的 BNB）打到 EOA 不产生事件，钱包直收无法观测，必须拒绝。
        self.enable_differ_mode(address_suffix="d01")
        invoice = self.create_invoice(out_no="payment-differ-bnb")

        with self.assertRaisesMessage(
            Invoice.InvoiceAllocationError, "钱包直收不支持该链原生币"
        ):
            invoice._allocate_differ_payment(
                self.chain_b.native_coin, self.chain_b, Decimal("0.05")
            )

    def test_differ_payment_query_count_independent_of_address_pool(self):
        # 占用组合一次查出、内存挑选：地址数 × 偏移档数不能放大成同等数量的查询。
        self.enable_differ_mode(address_suffix="d01")
        for index in range(2, 6):
            self.add_differ_address(address_suffix=f"d0{index}", sort_order=index)
        for index in range(5):
            self.create_invoice(out_no=f"payment-differ-queries-{index}").select_method(
                self.crypto, self.chain_a
            )
        invoice = self.create_invoice(out_no="payment-differ-queries-next")

        # 1 次查启用地址 + 1 次查已占用组合。
        with self.assertNumQueries(2):
            pay_address, pay_amount = invoice._allocate_differ_payment(
                self.crypto, self.chain_a, Decimal("10")
            )

        self.assertEqual(
            pay_address, Web3.to_checksum_address(f"0x{int('d01', 16):040x}")
        )
        self.assertEqual(pay_amount, Decimal("10.01"))

    @patch("invoices.service.send_saas_callback")
    @patch("invoices.service.WebhookService.create_event")
    @patch("invoices.service.InvoiceService.schedule_collect_for_invoice")
    def test_confirm_differ_invoice_does_not_schedule_collect(
        self,
        schedule_collect_mock,
        _create_event_mock,
        _send_saas_callback_mock,
    ):
        self.enable_differ_mode()
        invoice = self.create_invoice(out_no="payment-differ-confirm")
        invoice.select_method(self.crypto, self.chain_a)
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )
        self.assertTrue(InvoiceService.try_match_invoice(transfer))
        Transfer.objects.filter(pk=transfer.pk).update(status=TransferStatus.CONFIRMED)
        invoice.refresh_from_db()

        InvoiceService.confirm_invoice(invoice)

        schedule_collect_mock.assert_not_called()
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.COMPLETED)

    @patch("invoices.service.send_saas_callback")
    @patch("invoices.service.WebhookService.create_event")
    @patch("invoices.service.InvoiceService.schedule_collect_for_invoice")
    def test_stale_drop_cannot_delete_confirmed_invoice_transfer(self, *_mocks):
        # 同一转账的两个确认任务重叠（每日 reap 补派能制造）：一个凭成功回执确认并完成
        # 账单，另一个拿着确认前读到的对象、凭 FAILED 回执调用 drop()。reap 的 MISSING
        # 分支同理。已确认是终态，陈旧结论不能把它删掉、让已完成账单丢失转账关联。
        self.enable_differ_mode()
        invoice = self.create_invoice(out_no="stale-drop-confirmed")
        invoice.select_method(self.crypto, self.chain_a)
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )
        self.assertTrue(InvoiceService.try_match_invoice(transfer))
        stale_transfer = Transfer.objects.get(pk=transfer.pk)

        Transfer.objects.get(pk=transfer.pk).confirm()
        stale_transfer.drop()

        self.assertTrue(
            Transfer.objects.filter(
                pk=transfer.pk, status=TransferStatus.CONFIRMED
            ).exists()
        )
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.COMPLETED)
        self.assertEqual(invoice.transfer_id, transfer.pk)


class InvoiceFinalizeMethodsOrderingTests(TestCase):
    def test_requested_chain_codes_are_sorted_by_chain_sort_order(self):
        project = Project.objects.create(
            name="Method Order Project",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        crypto = Crypto.objects.create(
            name="Tether Ordered",
            symbol="USDTO",
            coingecko_id="tether-ordered",
        )
        eth_chain = Chain(
            code=ChainCode.Ethereum,
            type=ChainType.EVM,
            rpc="http://ethereum.invalid",
            active=True,
            sort_order=20,
        )
        bsc_chain = Chain(
            code=ChainCode.BSC,
            type=ChainType.EVM,
            rpc="http://bsc.invalid",
            active=True,
            sort_order=10,
        )
        Chain.objects.bulk_create([eth_chain, bsc_chain])
        eth_chain.refresh_from_db()
        bsc_chain.refresh_from_db()
        CryptoOnChain.objects.create(
            crypto=crypto,
            chain=eth_chain,
            address="0x0000000000000000000000000000000000000001",
            decimals=6,
        )
        CryptoOnChain.objects.create(
            crypto=crypto,
            chain=bsc_chain,
            address="0x0000000000000000000000000000000000000002",
            decimals=6,
        )
        project.evm_vault = "0x0000000000000000000000000000000000000003"
        project.save(update_fields=["evm_vault"])

        methods = InvoiceService.finalize_methods(
            project=project,
            requested={crypto.symbol: [eth_chain.code, bsc_chain.code]},
        )

        self.assertEqual(methods, {crypto.symbol: [bsc_chain.code, eth_chain.code]})


class InvoicePaymentSelectionConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create(username="merchant-concurrency")
        self.project = Project.objects.create(
            name="ConcurrencyProject",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        self.crypto = Crypto.objects.create(
            name="Tether USD Concurrency",
            symbol="USDTC",
            prices={"USD": "1"},
            coingecko_id="tether-invoice-concurrency",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000C11"
            ),
            decimals=6,
        )
        Fiat.objects.get_or_create(code="USD")
        self.project.evm_vault = "0x00000000000000000000000000000000000000A1"
        self.project.save(update_fields=["evm_vault"])

    def test_select_method_allocates_distinct_payments_under_concurrency(self):
        # 两个并发账单抢同一条链/币种支付组合时，必须各自拿到不同当前支付指引。
        invoice1 = Invoice.objects.create(
            project=self.project,
            out_no="con-1",
            title="Concurrent 1",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTC": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        invoice2 = Invoice.objects.create(
            project=self.project,
            out_no="con-2",
            title="Concurrent 2",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTC": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        barrier = threading.Barrier(2)
        results: list[tuple[int, str, str]] = []
        errors: list[Exception] = []

        def allocate(invoice_id: int) -> None:
            close_old_connections()
            try:
                invoice = Invoice.objects.get(pk=invoice_id)
                barrier.wait()
                invoice.select_method(self.crypto, self.chain)
                invoice.refresh_from_db()
                results.append(
                    (
                        invoice.pk,
                        invoice.pay_address,
                        str(invoice.pay_amount),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                # 线程内新开的数据库连接必须显式关闭，否则 TransactionTestCase flush 易死锁。
                connections.close_all()

        threads = [
            threading.Thread(target=allocate, args=(invoice1.pk,)),
            threading.Thread(target=allocate, args=(invoice2.pk,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertEqual(len({(address, amount) for _, address, amount in results}), 2)


class DifferRecipientAddressDeleteConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.project = Project.objects.create(
            name="DifferDeleteRace",
            evm_invoice_receiving_mode=InvoiceReceivingMode.Differ,
        )
        self.crypto = Crypto.objects.create(
            name="Tether Race",
            symbol="USDTR",
            prices={"USD": "1"},
            coingecko_id="tether-differ-delete-race",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000C21"
            ),
            decimals=6,
        )
        Fiat.objects.get_or_create(code="USD")
        self.recipient = DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000D21"
            ),
        )

    def test_delete_waits_for_inflight_allocation_and_is_rejected(self):
        # 分配事务尚未提交时发起删除：删除必须等分配提交后再检查，从而看到新的
        # 待支付账单并拒绝；否则地址会被删掉，这张账单的付款将无法入账。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="race-1",
            title="Race",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTR": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        allocated = threading.Event()
        release = threading.Event()
        delete_errors: list[Exception] = []
        allocate_errors: list[Exception] = []

        def allocate() -> None:
            close_old_connections()
            try:
                with db_transaction.atomic():
                    Invoice.objects.get(pk=invoice.pk).select_method(
                        self.crypto, self.chain
                    )
                    allocated.set()
                    release.wait(timeout=10)
            except Exception as exc:  # noqa: BLE001
                allocate_errors.append(exc)
                allocated.set()
            finally:
                connections.close_all()

        def delete() -> None:
            close_old_connections()
            try:
                DifferRecipientAddress.objects.get(pk=self.recipient.pk).delete()
            except Exception as exc:  # noqa: BLE001
                delete_errors.append(exc)
            finally:
                connections.close_all()

        allocator = threading.Thread(target=allocate)
        allocator.start()
        self.assertTrue(allocated.wait(timeout=10))
        deleter = threading.Thread(target=delete)
        deleter.start()
        # 给删除留出时间：若没有行锁互斥，它会在分配提交前完成删除。
        time.sleep(0.5)
        release.set()
        allocator.join()
        deleter.join()

        self.assertFalse(allocate_errors)
        self.assertEqual(len(delete_errors), 1)
        self.assertIsInstance(delete_errors[0], DjangoValidationError)
        self.assertTrue(
            DifferRecipientAddress.objects.filter(pk=self.recipient.pk).exists()
        )
        invoice.refresh_from_db()
        self.assertEqual(invoice.pay_address, self.recipient.address)


class InvoiceCreateAmountValidationTests(TestCase):
    """建单金额按法币口径校验：最多两位小数、最小 0.01。"""

    def validate_amount(self, value):
        return InvoiceCreateSerializer().fields["amount"].run_validation(value)

    def test_accepts_two_decimal_places_and_minimum(self):
        self.assertEqual(self.validate_amount("29.99"), Decimal("29.99"))
        self.assertEqual(self.validate_amount("0.01"), Decimal("0.01"))

    def test_rejects_more_than_two_decimal_places(self):
        # 法币金额超过两位小数没有意义，必须拒绝而不是静默四舍五入，
        # 否则商户侧金额与账单金额不一致。
        with self.assertRaises(ValidationError):
            self.validate_amount("29.999")

    def test_rejects_amount_below_minimum(self):
        with self.assertRaises(ValidationError):
            self.validate_amount("0.00")


@override_settings(WEBHOOK_ALLOW_INTERNAL_TARGETS=False)
class InvoiceCreateNotifyUrlValidationTests(TestCase):
    """notify_url 只接受投递时能送达的地址。"""

    def test_rejects_http_notify_url(self):
        # 投递只接受 https；建单时放行 http，付款后的通知会直接投递失败。
        with self.assertRaises(ValidationError):
            InvoiceCreateSerializer().validate_notify_url(
                "http://merchant.example.com/notify"
            )

    def test_accepts_https_notify_url(self):
        url = "https://merchant.example.com/notify"
        self.assertEqual(InvoiceCreateSerializer().validate_notify_url(url), url)


class InvoiceWaitingCapacityTests(TestCase):
    """项目待支付账单达到上限后拒绝建单；原生与 EPay 建单共用这一判据。"""

    def setUp(self):
        Fiat.objects.get_or_create(code="USD")
        self.project = Project.objects.create(name="WaitingCapacity")

    def create_invoices(self, count, *, status=InvoiceStatus.WAITING, prefix="w"):
        Invoice.objects.bulk_create(
            [
                Invoice(
                    project=self.project,
                    out_no=f"{prefix}-{index}",
                    title="t",
                    currency_id="USD",
                    amount=Decimal("1"),
                    methods={},
                    status=status,
                    expires_at=timezone.now() + timedelta(minutes=10),
                )
                for index in range(count)
            ]
        )

    def test_rejects_when_waiting_reaches_cap(self):
        self.create_invoices(MAX_WAITING_INVOICES_PER_PROJECT)

        with self.assertRaises(APIError) as ctx:
            InvoiceService.ensure_waiting_capacity(self.project)

        self.assertEqual(ctx.exception.error_code, ErrorCode.TOO_MANY_WAITING)

    def test_finished_invoices_do_not_count(self):
        self.create_invoices(MAX_WAITING_INVOICES_PER_PROJECT - 1)
        self.create_invoices(5, status=InvoiceStatus.COMPLETED, prefix="c")
        self.create_invoices(5, status=InvoiceStatus.EXPIRED, prefix="e")

        InvoiceService.ensure_waiting_capacity(self.project)


class InvoiceCreateCallbackUrlLengthTests(TestCase):
    """回调地址超过入库列宽时在入口拒绝，而不是入库时 500。"""

    def test_rejects_callback_url_longer_than_column(self):
        too_long = "https://merchant.example.com/notify?" + "a" * 200
        for field in ("notify_url", "return_url"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                InvoiceCreateSerializer().fields[field].run_validation(too_long)


class InvoiceDuplicateOutNoTests(TestCase):
    def setUp(self):
        # 屏蔽 SaaS 权限回调，避免单测触发真实 HTTP 请求
        patcher = patch("invoices.viewsets.check_saas_permission")
        self.mock_check_saas = patcher.start()
        self.addCleanup(patcher.stop)

    def test_create_rejects_unsupported_pricing_fiat_with_clear_error(self):
        project = Project.objects.create(name="UnsupportedCurrencyProject")
        request = APIRequestFactory().post(
            "/v1/invoice",
            {
                "out_no": "bad-currency",
                "title": "Bad currency",
                "currency": "JPY",
                "amount": "1.00",
            },
            format="json",
            HTTP_XC_APPID=project.appid,
        )

        response = InvoiceViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], ErrorCode.INVALID_INVOICE_CURRENCY.code)
        self.assertEqual(response.data["message"], "不支持的计价法币")
        self.assertEqual(response.data["detail"], "JPY")

    def test_create_recovers_from_real_unique_conflict_inside_transaction(self):
        """真实唯一约束冲突后，幂等兜底的重查必须仍能执行。

        全局 ATOMIC_REQUESTS=True 让整个请求跑在一个事务里。若建单 INSERT 不套
        savepoint，撞约束会把连接置为 needs_rollback，兜底分支的重查将抛
        TransactionManagementError，商户并发重试同一 out_no 时收到 500。
        用 mock 抛 IntegrityError 无法覆盖这条路径——它不会真正污染连接。
        """
        project, existing = self._idempotency_fixtures()

        original_filter = Invoice.objects.filter
        precheck_calls = []

        def filter_blind_to_existing_once(*args, **kwargs):
            # 模拟并发：预检时另一请求的 INSERT 尚未提交，这里看不到已有账单，
            # 于是本请求继续 INSERT 并真实撞上唯一约束。
            precheck_calls.append(1)
            if len(precheck_calls) == 1:
                return Invoice.objects.none()
            return original_filter(*args, **kwargs)

        with (
            patch(
                "invoices.viewsets.Invoice.objects.filter",
                side_effect=filter_blind_to_existing_once,
            ),
            patch("invoices.viewsets.InvoiceService.finalize_methods", return_value={}),
        ):
            response = self._create_with_stub_serializer(
                project, self._matching_validated_data()
            )

        # 参数与已有账单全等，应走条件幂等返回旧单，而不是 500。
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["sys_no"], existing.sys_no)
        self.assertEqual(Invoice.objects.filter(project=project).count(), 1)

    def test_viewset_create_translates_unique_conflict_to_api_error(self):
        # 并发重复 out_no 命中数据库唯一约束时，接口必须返回业务错误而不是 500。
        project = Project.objects.create(
            name="DuplicateInvoiceProject",
        )
        request = APIRequestFactory().post(
            "/v1/invoice",
            {},
            format="json",
            HTTP_XC_APPID=project.appid,
        )
        serializer = SimpleNamespace(
            is_valid=Mock(return_value=True),
            validated_data={
                "out_no": "dup-order",
                "title": "Duplicate",
                "currency": "USD",
                "amount": Decimal("1"),
                "methods": {"ETH": [ChainCode.Ethereum]},
                "duration": 10,
            },
            errors={},
        )

        with (
            patch.object(InvoiceViewSet, "get_serializer", return_value=serializer),
            patch(
                "invoices.viewsets.InvoiceService.finalize_methods",
                return_value=serializer.validated_data["methods"],
            ),
            patch(
                "invoices.viewsets.Invoice.objects.create",
                side_effect=IntegrityError,
            ),
        ):
            response = InvoiceViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], ErrorCode.DUPLICATE_OUT_NO.code)

    def _idempotency_fixtures(self, **invoice_overrides):
        project = Project.objects.create(name="IdempotentInvoiceProject")
        Fiat.objects.get_or_create(code="USD")
        defaults = {
            "project": project,
            "out_no": "idem-order",
            "title": "Idempotent",
            "currency_id": "USD",
            "amount": Decimal("10"),
            "methods": {},
            "notify_url": "https://merchant.example.com/notify",
            "return_url": "",
            "expires_at": timezone.now() + timedelta(minutes=10),
        }
        defaults.update(invoice_overrides)
        existing = Invoice.objects.create(**defaults)
        return project, existing

    def _create_with_stub_serializer(self, project, validated_data):
        request = APIRequestFactory().post(
            "/v1/invoice",
            {},
            format="json",
            HTTP_XC_APPID=project.appid,
        )
        serializer = SimpleNamespace(
            is_valid=Mock(return_value=True),
            validated_data=validated_data,
            errors={},
        )
        with patch.object(InvoiceViewSet, "get_serializer", return_value=serializer):
            return InvoiceViewSet.as_view({"post": "create"})(request)

    def _matching_validated_data(self):
        return {
            "out_no": "idem-order",
            "title": "Idempotent",
            "currency": "USD",
            "amount": Decimal("10"),
            "methods": {},
            "duration": 10,
            "notify_url": "https://merchant.example.com/notify",
            "return_url": "",
        }

    def test_create_is_idempotent_when_out_no_and_params_match(self):
        # 同 out_no 且关键参数全等视为同一请求的重试：返回已有账单而非报错，
        # 覆盖「首次响应丢失后商户重发」的场景。
        project, existing = self._idempotency_fixtures()

        response = self._create_with_stub_serializer(
            project, self._matching_validated_data()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["sys_no"], existing.sys_no)
        self.assertEqual(Invoice.objects.filter(project=project).count(), 1)

    def test_create_rejects_out_no_reuse_with_different_params(self):
        # 同 out_no 但参数已变（如金额）不是重试而是商户侧冲突，
        # 静默返回旧账单会掩盖 bug，必须报 DUPLICATE_OUT_NO。
        project, _existing = self._idempotency_fixtures()
        changed = self._matching_validated_data()
        changed["amount"] = Decimal("11")

        response = self._create_with_stub_serializer(project, changed)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], ErrorCode.DUPLICATE_OUT_NO.code)

    def _create_via_api(self, project, **overrides):
        payload = {
            "out_no": "idem-order",
            "title": "Idempotent",
            "currency": "USD",
            "amount": "10",
            "notify_url": "https://merchant.example.com/notify",
        }
        payload.update(overrides)
        request = APIRequestFactory().post(
            "/v1/invoice",
            payload,
            format="json",
            HTTP_XC_APPID=project.appid,
        )
        return InvoiceViewSet.as_view({"post": "create"})(request)

    # 注：DRF 异常处理会把请求事务标记为回滚，TestCase 内报错请求之后无法再查库，
    # 故每个测试至多一次报错请求，且放在最后。

    @override_settings(DEBUG=False)
    def test_retry_returns_existing_invoice_when_waiting_capacity_full(self):
        # 项目待支付已满额时，原请求的重试必须仍能拿回已建好的账单；
        # 容量上限只约束真正的新建，新 out_no 照常被拒。
        project, existing = self._idempotency_fixtures()

        with patch("invoices.service.MAX_WAITING_INVOICES_PER_PROJECT", 1):
            retry = self._create_via_api(project)
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(retry.data["sys_no"], existing.sys_no)
            self.assertEqual(Invoice.objects.filter(project=project).count(), 1)

            fresh = self._create_via_api(project, out_no="new-order")

        self.assertEqual(fresh.status_code, 400)
        self.assertEqual(fresh.data["code"], ErrorCode.TOO_MANY_WAITING.code)

    @override_settings(DEBUG=False)
    def test_conflicting_out_no_reports_duplicate_when_waiting_capacity_full(self):
        # 参数不一致仍是商户侧冲突，不因满额而被掩盖成容量错误。
        project, _existing = self._idempotency_fixtures()

        with patch("invoices.service.MAX_WAITING_INVOICES_PER_PROJECT", 1):
            conflict = self._create_via_api(project, amount="11")

        self.assertEqual(conflict.status_code, 400)
        self.assertEqual(conflict.data["code"], ErrorCode.DUPLICATE_OUT_NO.code)

    def test_retry_returns_existing_invoice_when_methods_unavailable(self):
        # 商户事后关闭了原支付方式（此项目已无任何可用收款方式），原请求重试
        # 仍返回已有账单；methods 不参与幂等比较，也不应在重试时被重新收敛。
        project, existing = self._idempotency_fixtures()
        with self.assertRaises(APIError) as ctx:
            InvoiceService.finalize_methods(project=project, requested={})
        self.assertEqual(ctx.exception.error_code, ErrorCode.NO_RECIPIENT_ADDRESS)

        retry = self._create_via_api(project)

        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.data["sys_no"], existing.sys_no)

    def test_create_rejects_out_no_reuse_across_protocol(self):
        # EPay 建的账单共用 out_no 命名空间，即便参数全等也不跨协议幂等返回。
        project, _existing = self._idempotency_fixtures(
            protocol=InvoiceProtocol.EPAY_V1
        )

        response = self._create_with_stub_serializer(
            project, self._matching_validated_data()
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], ErrorCode.DUPLICATE_OUT_NO.code)


class InvoicePublicRetrieveCacheTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.project = Project.objects.create(name="PublicCacheProject")
        Fiat.objects.get_or_create(code="USD")

    def create_invoice(self, *, status_value: str, out_no: str) -> Invoice:
        return Invoice.objects.create(
            project=self.project,
            out_no=out_no,
            title="Public cache invoice",
            currency_id="USD",
            amount=Decimal("10"),
            methods={},
            status=status_value,
            expires_at=timezone.now() + timedelta(minutes=10),
        )

    def retrieve_response(self, sys_no: str):
        request = self.factory.get(f"/v1/invoice/{sys_no}")
        return InvoiceViewSet.as_view({"get": "retrieve"})(request, sys_no=sys_no)

    def test_retrieve_returns_cached_public_invoice_without_database_lookup(self):
        cached_data = {"sys_no": "INV-CACHED", "status": InvoiceStatus.COMPLETED}

        with (
            patch("invoices.viewsets.cache") as cache_mock,
            patch.object(
                InvoiceViewSet,
                "get_object",
                side_effect=AssertionError("cache hit should not load invoice"),
            ),
        ):
            cache_mock.get.return_value = cached_data

            response = self.retrieve_response("INV-CACHED")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, cached_data)
        cache_mock.get.assert_called_once_with(invoice_public_cache_key("INV-CACHED"))
        cache_mock.set.assert_not_called()

    def test_retrieve_caches_waiting_invoice_for_two_seconds(self):
        invoice = self.create_invoice(
            status_value=InvoiceStatus.WAITING,
            out_no="public-cache-waiting",
        )

        with patch("invoices.viewsets.cache") as cache_mock:
            cache_mock.get.return_value = None

            response = self.retrieve_response(invoice.sys_no)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], InvoiceStatus.WAITING)
        cache_mock.set.assert_called_once()
        self.assertEqual(
            cache_mock.set.call_args.args[0],
            invoice_public_cache_key(invoice.sys_no),
        )
        self.assertEqual(
            cache_mock.set.call_args.kwargs["timeout"],
            INVOICE_PUBLIC_WAITING_CACHE_TTL,
        )

    def test_retrieve_caches_non_waiting_invoice_for_one_hour(self):
        for status_value in (InvoiceStatus.COMPLETED, InvoiceStatus.EXPIRED):
            with self.subTest(status=status_value):
                invoice = self.create_invoice(
                    status_value=status_value,
                    out_no=f"public-cache-{status_value}",
                )

                with patch("invoices.viewsets.cache") as cache_mock:
                    cache_mock.get.return_value = None

                    response = self.retrieve_response(invoice.sys_no)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["status"], status_value)
                cache_mock.set.assert_called_once()
                self.assertEqual(
                    cache_mock.set.call_args.args[0],
                    invoice_public_cache_key(invoice.sys_no),
                )
                self.assertEqual(
                    cache_mock.set.call_args.kwargs["timeout"],
                    INVOICE_PUBLIC_NON_WAITING_CACHE_TTL,
                )


class InvoicePublicThrottleTests(TestCase):
    # 限流计数落在真实 Redis（default cache），按专用 IP 前后清理，避免跨用例串扰。
    CLIENT_IP = "198.51.100.200"

    def setUp(self):
        self.clear_throttle_keys()
        self.addCleanup(self.clear_throttle_keys)

    def clear_throttle_keys(self):
        cache.delete_pattern(f"throttle_*{self.CLIENT_IP}*")

    def test_rotating_sys_no_cannot_escape_ip_level_limit(self):
        # 单号级桶按 sys_no + IP 分桶；每次换一个 sys_no，仍必须在 IP 总量桶上被拦。
        with patch.dict(
            InvoicePublicIPThrottle.THROTTLE_RATES, {"invoice_public_ip": "2/minute"}
        ):
            statuses = [
                self.client.get(
                    f"/v1/invoice/INV000000RANDOM{index}",
                    REMOTE_ADDR=self.CLIENT_IP,
                ).status_code
                for index in range(3)
            ]

        self.assertNotEqual(statuses[0], 429)
        self.assertNotEqual(statuses[1], 429)
        self.assertEqual(statuses[2], 429)

    def test_select_method_shares_ip_level_limit(self):
        with patch.dict(
            InvoicePublicIPThrottle.THROTTLE_RATES, {"invoice_public_ip": "2/minute"}
        ):
            statuses = [
                self.client.post(
                    f"/v1/invoice/INV000000RANDOM{index}/select-method",
                    data={},
                    content_type="application/json",
                    REMOTE_ADDR=self.CLIENT_IP,
                ).status_code
                for index in range(3)
            ]

        self.assertEqual(statuses[2], 429)

    def test_ip_level_rejection_does_not_create_sys_no_throttle_keys(self):
        # IP 总量桶拒绝后必须立即返回，不能再为新 sys_no 写单号级限流键，
        # 否则换 sys_no 的请求即便全部 429，仍可无上限地往 Redis 里造键。
        with patch.dict(
            InvoicePublicIPThrottle.THROTTLE_RATES, {"invoice_public_ip": "1/minute"}
        ):
            statuses = [
                self.client.get(
                    f"/v1/invoice/INV000000RANDOM{index}",
                    REMOTE_ADDR=self.CLIENT_IP,
                ).status_code
                for index in range(4)
            ]

        self.assertEqual(statuses[1:], [429, 429, 429])
        self.assertEqual(
            len(cache.keys(f"throttle_invoice_retrieve_*{self.CLIENT_IP}*")), 1
        )


class InvoiceAllowedMethodsCapabilityTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_contract_available_methods_exposes_evm_for_vault_project(self):
        project = Project.objects.create(
            name="Invoice Contract Only Project",
            evm_vault="0x0000000000000000000000000000000000008801",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        usdt = Crypto.objects.create(
            name="Tether USD EVM",
            symbol="USDTEVMCO",
            coingecko_id="tether-evm-contract-only",
        )
        eth_chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        CryptoOnChain.objects.create(
            crypto=usdt,
            chain=eth_chain,
            address="0x0000000000000000000000000000000000008802",
            decimals=6,
        )

        methods = Invoice.available_methods(project)

        self.assertEqual(methods[usdt.symbol], [eth_chain.code])

    def test_differ_available_methods_exposes_evm_without_vault(self):
        project = Project.objects.create(
            name="Invoice Differ EVM Project",
            evm_invoice_receiving_mode=InvoiceReceivingMode.Differ,
            tron_invoice_receiving_mode=InvoiceReceivingMode.Differ,
        )
        usdt = Crypto.objects.create(
            name="Tether USD EVM Differ",
            symbol="USDTEVMDIFF",
            coingecko_id="tether-evm-differ",
        )
        eth_chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        CryptoOnChain.objects.create(
            crypto=usdt,
            chain=eth_chain,
            address="0x0000000000000000000000000000000000008812",
            decimals=6,
        )
        DifferRecipientAddress.objects.create(
            project=project,
            chain_type=ChainType.EVM,
            address="0x0000000000000000000000000000000000008813",
        )

        methods = Invoice.available_methods(project)

        self.assertEqual(methods[usdt.symbol], [eth_chain.code])

    def test_differ_available_methods_excludes_native_coin(self):
        project = Project.objects.create(
            name="Invoice Differ Native Project",
            evm_invoice_receiving_mode=InvoiceReceivingMode.Differ,
            tron_invoice_receiving_mode=InvoiceReceivingMode.Differ,
        )
        eth_chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        eth = eth_chain.native_coin
        CryptoOnChain.objects.update_or_create(
            crypto=eth,
            chain=eth_chain,
            defaults={
                "address": "",
                "decimals": 18,
                "active": True,
            },
        )
        DifferRecipientAddress.objects.create(
            project=project,
            chain_type=ChainType.EVM,
            address="0x0000000000000000000000000000000000008823",
        )

        methods = Invoice.available_methods(project)

        self.assertNotIn(eth.symbol, methods)

    def test_differ_available_methods_allows_other_chain_native_listed_as_token(self):
        # ETH 以 BEP20 上架 BSC 是合约币，钱包直收按金额匹配即可，应当开放；
        # 不能因 Crypto.is_native 为真被当成 BSC 原生币排除。
        project = Project.objects.create(
            name="Invoice Differ ETH On BSC Project",
            evm_invoice_receiving_mode=InvoiceReceivingMode.Differ,
            tron_invoice_receiving_mode=InvoiceReceivingMode.Differ,
        )
        bsc_chain = create_active_evm_test_chain(code=ChainCode.BSC)
        eth, _ = Crypto.objects.update_or_create(
            symbol="ETH",
            defaults={
                "name": "ETH",
                "coingecko_id": "ethereum",
                "is_native": True,
                "prices": {"USD": "3000"},
            },
        )
        cache.delete("ETH_scale")
        CryptoOnChain.objects.create(
            crypto=eth,
            chain=bsc_chain,
            address="0x0000000000000000000000000000000000008831",
            decimals=18,
        )
        DifferRecipientAddress.objects.create(
            project=project,
            chain_type=ChainType.EVM,
            address="0x0000000000000000000000000000000000008832",
        )

        methods = Invoice.available_methods(project)

        self.assertTrue(eth.is_native)
        self.assertEqual(methods.get(eth.symbol), [bsc_chain.code])

    def test_differ_available_methods_allows_tron_native_coin(self):
        # Tron 原生 TRX 在钱包直收模式可用：逐块 TransferContract 扫描能观测 EOA 收原生。
        project = Project.objects.create(
            name="Invoice Differ Tron Native Project",
            evm_invoice_receiving_mode=InvoiceReceivingMode.Differ,
            tron_invoice_receiving_mode=InvoiceReceivingMode.Differ,
        )
        tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="",
            tron_api_key="tron-key",
            active=True,
        )
        trx = tron_chain.native_coin
        DifferRecipientAddress.objects.create(
            project=project,
            chain_type=ChainType.TRON,
            address="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
        )

        methods = Invoice.available_methods(project)

        self.assertEqual(methods.get(trx.symbol), [tron_chain.code])

    @override_settings(IS_SAAS=True, SAAS_API_TOKEN="xcash-saas-token")
    def test_available_methods_ignores_cached_saas_chain_crypto_whitelist(self):
        project = Project.objects.create(
            name="Invoice SaaS All Methods Project",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        eth_chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        bsc_chain = create_active_evm_test_chain(code=ChainCode.BSC)
        usdt = Crypto.objects.create(
            name="USDT SaaS Allowed",
            symbol="USDTSAASAM",
            coingecko_id="usdt-saas-allowed-methods",
        )
        usdc = Crypto.objects.create(
            name="USDC SaaS Denied",
            symbol="USDCSAASAM",
            coingecko_id="usdc-saas-allowed-methods",
        )
        CryptoOnChain.objects.create(
            crypto=usdt,
            chain=eth_chain,
            address="0x0000000000000000000000000000000000009911",
            decimals=6,
        )
        CryptoOnChain.objects.create(
            crypto=usdt,
            chain=bsc_chain,
            address="0x0000000000000000000000000000000000009912",
            decimals=6,
        )
        CryptoOnChain.objects.create(
            crypto=usdc,
            chain=eth_chain,
            address="0x0000000000000000000000000000000000009913",
            decimals=6,
        )
        project.evm_vault = "0x0000000000000000000000000000000000009914"
        project.save(update_fields=["evm_vault"])
        cache.set(
            f"saas:permission:{project.appid}",
            {
                "frozen": False,
                "allowed_chain_codes": [eth_chain.code],
                "allowed_crypto_symbols": [usdt.symbol],
            },
            None,
        )

        methods = Invoice.available_methods(project)

        self.assertIn(usdt.symbol, methods)
        self.assertIn(usdc.symbol, methods)
        self.assertEqual(set(methods[usdt.symbol]), {eth_chain.code, bsc_chain.code})
        self.assertEqual(methods[usdc.symbol], [eth_chain.code])


class InvoiceContractBillingValidationTests(TestCase):
    """账单最终 methods 生成只暴露当前 VaultSlot 支持的 EVM 链。"""

    def setUp(self):
        cache.clear()
        # 本类聚焦链门控；原生币收款开通（SaaS predeploy）的专项行为见 projects/tests.py
        predeploy_patcher = patch(
            "projects.service.get_saas_predeploy_enabled", return_value=True
        )
        predeploy_patcher.start()
        self.addCleanup(predeploy_patcher.stop)
        self.project = Project.objects.create(
            name="Invoice Mixed Billing Project",
            evm_vault="0x0000000000000000000000000000000000007801",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        self.usdt = Crypto.objects.create(
            name="Tether USD",
            symbol="USDT",
            coingecko_id="usdt-mixed-billing",
        )
        Fiat.objects.get_or_create(code="USD")
        self.eth_chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        self.tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="http://tron.invalid",
            tron_api_key="tron-key",
            active=True,
        )
        CryptoOnChain.objects.create(
            crypto=self.usdt,
            chain=self.eth_chain,
            address="0x0000000000000000000000000000000000007802",
            decimals=6,
        )
        CryptoOnChain.objects.create(
            crypto=self.usdt,
            chain=self.tron_chain,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )

    def finalize(self, *, methods):
        return InvoiceService.finalize_methods(project=self.project, requested=methods)

    def test_default_methods_filters_out_tron(self):
        # 不传 methods：默认暴露全部可用收款方式（ETH 原生 + USDT）；计价货币恒为法币，
        # 不再把 methods 收敛到单一币种。但全局智能合约模式下 Tron 未通过运行时门控，
        # 故仍不出现在结果里。
        self.assertEqual(
            self.finalize(methods={}),
            {
                self.eth_chain.native_coin.symbol: [self.eth_chain.code],
                self.usdt.symbol: [self.eth_chain.code],
            },
        )

    def test_native_coin_hidden_when_saas_predeploy_not_enabled(self):
        # SaaS 未开通原生币收款：合约收款模式不提供 EVM 原生币，代币不受影响
        with patch("projects.service.get_saas_predeploy_enabled", return_value=False):
            self.assertEqual(
                self.finalize(methods={}),
                {self.usdt.symbol: [self.eth_chain.code]},
            )

    def test_native_coin_kept_in_differ_mode_when_predeploy_not_enabled(self):
        # 钱包直收不需要部署合约，不查也不受原生币收款开通限制
        self.project.evm_invoice_receiving_mode = InvoiceReceivingMode.Differ
        self.project.save(update_fields=["evm_invoice_receiving_mode"])
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address="0x0000000000000000000000000000000000007804",
        )

        with patch(
            "projects.service.get_saas_predeploy_enabled", return_value=False
        ) as predeploy:
            methods = Invoice.available_methods(self.project)

        self.assertIn(self.eth_chain.code, methods[self.usdt.symbol])
        predeploy.assert_not_called()

    def test_explicit_tron_rejected(self):
        # 显式要求 Tron，但全局智能合约模式下 Tron 运行时未就绪，拒绝。
        with self.assertRaises(APIError) as ctx:
            self.finalize(methods={self.usdt.symbol: [self.tron_chain.code]})
        self.assertEqual(ctx.exception.error_code, ErrorCode.NO_RECIPIENT_ADDRESS)

    def test_differ_methods_exposed_without_tron_vault_slot_runtime_gate(self):
        self.project.evm_invoice_receiving_mode = InvoiceReceivingMode.Differ
        self.project.tron_invoice_receiving_mode = InvoiceReceivingMode.Differ
        self.project.save(
            update_fields=["evm_invoice_receiving_mode", "tron_invoice_receiving_mode"]
        )
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address="0x0000000000000000000000000000000000007803",
        )
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.TRON,
            address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        )

        methods = Invoice.available_methods(self.project)

        self.assertEqual(
            set(methods[self.usdt.symbol]),
            {self.eth_chain.code, self.tron_chain.code},
        )

    def test_select_method_allocates_tron_differ_address(self):
        self.project.evm_invoice_receiving_mode = InvoiceReceivingMode.Differ
        self.project.tron_invoice_receiving_mode = InvoiceReceivingMode.Differ
        self.project.save(
            update_fields=["evm_invoice_receiving_mode", "tron_invoice_receiving_mode"]
        )
        differ_address = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.TRON,
            address=differ_address,
        )
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="tron-differ-select-method",
            title="tron",
            currency_id="USD",
            amount=Decimal("10"),
            methods={self.usdt.symbol: [self.tron_chain.code]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        selected = invoice.select_method(self.usdt, self.tron_chain)

        self.assertTrue(selected)
        invoice.refresh_from_db()
        self.assertEqual(invoice.chain, self.tron_chain)
        self.assertEqual(invoice.pay_address, differ_address)
        self.assertEqual(invoice.pay_amount, Decimal("10.00"))
        self.assertFalse(
            VaultSlot.objects.filter(
                chain=self.tron_chain,
                project=self.project,
                address=invoice.pay_address,
            ).exists()
        )

    def test_tron_methods_exposed_for_tron_vault_project(self):
        self.project.evm_invoice_receiving_mode = InvoiceReceivingMode.VaultSlot
        self.project.tron_invoice_receiving_mode = InvoiceReceivingMode.VaultSlot
        self.project.tron_vault = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"
        self.project.save(
            update_fields=[
                "evm_invoice_receiving_mode",
                "tron_invoice_receiving_mode",
                "tron_vault",
            ]
        )

        methods = Invoice.available_methods(self.project)

        self.assertEqual(
            set(methods[self.usdt.symbol]),
            {self.eth_chain.code, self.tron_chain.code},
        )

    def test_select_method_allocates_tron_vault_slot(self):
        from chains.models import VaultSlot

        self.project.evm_invoice_receiving_mode = InvoiceReceivingMode.VaultSlot
        self.project.tron_invoice_receiving_mode = InvoiceReceivingMode.VaultSlot
        self.project.tron_vault = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"
        self.project.save(
            update_fields=[
                "evm_invoice_receiving_mode",
                "tron_invoice_receiving_mode",
                "tron_vault",
            ]
        )
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="tron-select-method",
            title="tron",
            currency_id="USD",
            amount=Decimal("10"),
            methods={self.usdt.symbol: [self.tron_chain.code]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        with patch.dict(
            TRON_VAULT_SLOT_CONTRACT_ADDRESSES,
            {
                ChainCode.Tron: VaultSlotContractAddresses(
                    factory="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
                    implementation="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
                )
            },
        ):
            selected = invoice.select_method(self.usdt, self.tron_chain)

        self.assertTrue(selected)
        invoice.refresh_from_db()
        self.assertEqual(invoice.chain, self.tron_chain)
        self.assertTrue(invoice.pay_address.startswith("T"))
        self.assertTrue(
            VaultSlot.objects.filter(
                chain=self.tron_chain,
                project=self.project,
                address=invoice.pay_address,
            ).exists()
        )


class InvoiceConfirmStatusTests(TestCase):
    """confirm_invoice 的状态前置校验测试。"""

    def setUp(self):
        self.user = User.objects.create(username="merchant-status")
        self.project = Project.objects.create(
            name="StatusProject",
        )
        Fiat.objects.get_or_create(code="USD")
        self.crypto = Crypto.objects.create(
            name="Status USDT",
            symbol="STATUS-USDT",
            prices={"USD": "1"},
            coingecko_id="status-usdt",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.Ethereum)

    def _make_invoice(self, status):
        return Invoice.objects.create(
            project=self.project,
            out_no=f"status-{status}",
            title="Status test",
            currency_id="USD",
            amount=Decimal("10"),
            methods={},
            status=status,
            expires_at=timezone.now() + timedelta(minutes=10),
        )

    def test_confirm_invoice_rejects_unbound_payable_status(self):
        # Invoice 只有绑定已确认 Transfer 后才能完成；WAITING/EXPIRED 本身不是可确认事实。
        for bad_status in [
            InvoiceStatus.WAITING,
            InvoiceStatus.EXPIRED,
        ]:
            invoice = self._make_invoice(bad_status)
            with self.assertRaises(InvoiceStatusError):
                InvoiceService.confirm_invoice(invoice)

    @patch("invoices.service.send_saas_callback")
    @patch("invoices.service.WebhookService.create_event")
    def test_confirm_native_invoice_uses_invoice_notify_url(
        self, create_event_mock, _callback_mock
    ):
        # 原生 Invoice 若配置了账单级 notify_url，最终通知应投递到该地址；
        # 为空时 WebhookEvent.delivery_url 维持默认空串，由投递层 fallback 到 Project.webhook。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="status-native-notify",
            title="Status native notify",
            currency_id="USD",
            amount=Decimal("10"),
            methods={},
            status=InvoiceStatus.WAITING,
            protocol=InvoiceProtocol.NATIVE,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A01"
            ),
            pay_amount=Decimal("10"),
            notify_url="https://merchant.example.com/invoice-notify",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        transfer = Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash="0x" + "a1" * 32,
            crypto=self.crypto,
            from_address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A02"
            ),
            to_address=invoice.pay_address,
            value=Decimal("1000000000"),
            amount=invoice.pay_amount,
            status=TransferStatus.CONFIRMED,
            timestamp=int(timezone.now().timestamp()),
            datetime=timezone.now(),
        )
        Invoice.objects.filter(pk=invoice.pk).update(transfer=transfer)
        invoice.refresh_from_db()

        InvoiceService.confirm_invoice(invoice)

        self.assertEqual(
            create_event_mock.call_args.kwargs["delivery_url"],
            "https://merchant.example.com/invoice-notify",
        )

    @patch("invoices.service.send_saas_callback")
    @patch("invoices.service.WebhookService.create_event")
    def test_confirm_invoice_expires_public_cache(
        self, _create_event_mock, _callback_mock
    ):
        # EXPIRED 不是终局状态：迟到确认翻 COMPLETED 时必须失效公开缓存，
        # 否则支付页最长按非 WAITING TTL（1 小时）继续显示"已超时"。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="status-cache-expire",
            title="Status cache expire",
            currency_id="USD",
            amount=Decimal("10"),
            methods={},
            status=InvoiceStatus.EXPIRED,
            protocol=InvoiceProtocol.NATIVE,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A03"
            ),
            pay_amount=Decimal("10"),
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        transfer = Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash="0x" + "a2" * 32,
            crypto=self.crypto,
            from_address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A02"
            ),
            to_address=invoice.pay_address,
            value=Decimal("1000000000"),
            amount=invoice.pay_amount,
            status=TransferStatus.CONFIRMED,
            timestamp=int(timezone.now().timestamp()),
            datetime=timezone.now(),
        )
        Invoice.objects.filter(pk=invoice.pk).update(transfer=transfer)
        invoice.refresh_from_db()
        cache_key = invoice_public_cache_key(invoice.sys_no)
        cache.set(cache_key, {"status": InvoiceStatus.EXPIRED}, timeout=3600)

        with self.captureOnCommitCallbacks(execute=True):
            InvoiceService.confirm_invoice(invoice)

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.COMPLETED)
        self.assertIsNone(cache.get(cache_key))


class InvoiceWebhookPayloadTests(TestCase):
    """build_webhook_payload 边界测试：crypto/pay_amount 为 None 时不应崩溃。"""

    def setUp(self):
        self.user = User.objects.create(username="merchant-content")
        self.project = Project.objects.create(
            name="ContentProject",
        )
        Fiat.objects.get_or_create(code="USD")

    def test_payload_with_crypto_none(self):
        # 未选支付方式的账单，payload 应安全返回 None 字段而非抛异常。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="content-none",
            title="Content test",
            currency_id="USD",
            amount=Decimal("10"),
            methods={},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        payload = InvoiceService.build_webhook_payload(invoice)
        self.assertEqual(payload["type"], "invoice")
        self.assertIsNone(payload["data"]["crypto"])
        self.assertIsNone(payload["data"]["pay_amount"])
        self.assertIsNone(payload["data"]["chain"])
        self.assertIsNone(payload["data"]["hash"])
        self.assertIsNone(payload["data"]["block"])
        self.assertFalse(payload["data"]["confirmed"])
        self.assertNotIn("tx", payload)


class InvoiceExpiredMatchTests(TestCase):
    """过期 Invoice 的当前支付指引仍可按链上发生时间命中。"""

    def setUp(self):
        self.user = User.objects.create(username="merchant-expired-match")
        self.project = Project.objects.create(
            name="ExpiredMatchProject",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        self.crypto = Crypto.objects.create(
            name="Tether Expired",
            symbol="USDTE",
            prices={"USD": "1"},
            coingecko_id="tether-expired-match",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        Fiat.objects.get_or_create(code="USD")
        self.recipient_address = Web3.to_checksum_address(
            "0x00000000000000000000000000000000000000E1"
        )
        self.project.evm_vault = self.recipient_address
        self.project.save(update_fields=["evm_vault"])
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000e2"
            ),
            decimals=6,
        )

    def test_expired_invoice_can_still_match_current_payment_by_transfer_time(self):
        # scanner 可能晚于过期任务看到链上交易；只要交易发生在账单窗口内，
        # 当前支付指引仍应命中，避免误拒绝已按时付款的用户。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="expired-match-order",
            title="Expired match",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTE": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        invoice.select_method(self.crypto, self.chain)
        pay_address = invoice.pay_address
        pay_amount = invoice.pay_amount

        expired_at = timezone.now()
        Invoice.objects.filter(pk=invoice.pk).update(
            status=InvoiceStatus.EXPIRED,
            updated_at=expired_at,
        )

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.EXPIRED)

        # 链上付款在过期前发生（datetime 在 started_at 和 expires_at 之间）
        transfer_time = invoice.started_at + timedelta(seconds=30)
        transfer = Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash="0x" + "e1" * 32,
            crypto=self.crypto,
            from_address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000F1"
            ),
            to_address=pay_address,
            value=Decimal(pay_amount * Decimal("100000000")),
            amount=pay_amount,
            timestamp=int(transfer_time.timestamp()),
            datetime=transfer_time,
        )

        matched = InvoiceService.try_match_invoice(transfer)

        self.assertTrue(matched)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.EXPIRED)
        self.assertEqual(invoice.transfer_id, transfer.pk)


class FallbackInvoiceExpiredTests(TestCase):
    """fallback_invoice_expired 批量过期的逻辑测试。"""

    def setUp(self):
        self.user = User.objects.create(username="merchant-fallback")
        self.project = Project.objects.create(
            name="FallbackProject",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        self.crypto = Crypto.objects.create(
            name="Tether Fallback",
            symbol="USDTF",
            prices={"USD": "1"},
            coingecko_id="tether-fallback",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        Fiat.objects.get_or_create(code="USD")
        self.project.evm_vault = Web3.to_checksum_address(
            "0x00000000000000000000000000000000000000F1"
        )
        self.project.save(update_fields=["evm_vault"])
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000f2"
            ),
            decimals=6,
        )

    def test_fallback_expires_waiting_invoices(self):
        # fallback 任务应批量将过期的 WAITING 账单标记为 EXPIRED。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="fallback-order",
            title="Fallback test",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTF": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        invoice.select_method(self.crypto, self.chain)
        # 分配支付指引后再把账单推成过期，贴近真实时序
        # （select_method 锁内会拒绝已过期账单）。
        Invoice.objects.filter(pk=invoice.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )

        fallback_invoice_expired()

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.EXPIRED)

    def test_fallback_keeps_unexpired_waiting_invoice(self):
        # fallback 是账单过期的唯一机制，每个周期都会扫描；未到 expires_at 的账单
        # 必须原样保持 WAITING，不能被提前过期、释放其支付组合。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="fallback-unexpired",
            title="Fallback unexpired",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTF": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        invoice.select_method(self.crypto, self.chain)

        fallback_invoice_expired()

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.WAITING)

    def test_fallback_skips_waiting_invoice_with_observed_transfer(self):
        # 已观察到链上付款的 WAITING 账单正在等待 Transfer 确认，不应被 fallback 误过期。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="fallback-observed",
            title="Fallback observed",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTF": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        invoice.select_method(self.crypto, self.chain)
        # 同上：先分配支付指引，再把账单推成过期。
        Invoice.objects.filter(pk=invoice.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        transfer = Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "bb" * 32,
            hash="0x" + "f1" * 32,
            crypto=self.crypto,
            from_address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000F3"
            ),
            to_address=invoice.pay_address,
            value=Decimal(invoice.pay_amount * Decimal("100000000")),
            amount=invoice.pay_amount,
            timestamp=int(timezone.now().timestamp()),
            datetime=timezone.now(),
        )
        Invoice.objects.filter(pk=invoice.pk).update(transfer=transfer)

        fallback_invoice_expired()

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.WAITING)
        self.assertEqual(invoice.transfer_id, transfer.pk)


class FallbackExpiredAtomicityTests(TransactionTestCase):
    """验证 fallback_invoice_expired 不会过期已被真实撮合绑定付款的账单。"""

    def setUp(self):
        self.user = User.objects.create(username="merchant-atomic")
        self.project = Project.objects.create(
            name="AtomicProject",
            evm_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
            tron_invoice_receiving_mode=InvoiceReceivingMode.VaultSlot,
        )
        self.crypto = Crypto.objects.create(
            name="Tether Atomic",
            symbol="USDTA",
            prices={"USD": "1"},
            coingecko_id="tether-atomic",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        Fiat.objects.get_or_create(code="USD")
        self.project.evm_vault = Web3.to_checksum_address(
            "0x00000000000000000000000000000000000000A7"
        )
        self.project.save(update_fields=["evm_vault"])
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000a8"
            ),
            decimals=6,
        )

    def test_fallback_skips_already_matched_invoice(self):
        # 并发场景：fallback 执行时如果账单已绑定 Transfer，
        # select_for_update + transfer 条件应使其安全跳过，不会误过期。
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="atomic-order",
            title="Atomic test",
            currency_id="USD",
            amount=Decimal("10"),
            methods={"USDTA": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        invoice.select_method(self.crypto, self.chain)

        # 模拟在 fallback 执行前，账单已被匹配
        now = timezone.now()
        transfer = Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash="0x" + "a7" * 32,
            crypto=self.crypto,
            from_address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000B7"
            ),
            to_address=invoice.pay_address,
            value=Decimal(invoice.pay_amount * Decimal("100000000")),
            amount=invoice.pay_amount,
            timestamp=int(now.timestamp()),
            datetime=now,
        )
        InvoiceService.try_match_invoice(transfer)
        Invoice.objects.filter(pk=invoice.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        # fallback 应该安全跳过已观察到付款的账单
        fallback_invoice_expired()

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.WAITING)
        self.assertEqual(invoice.transfer_id, transfer.pk)


class InvoiceCreatePermissionCheckTests(TestCase):
    """v2 SaaS 模式：账单收款入口调用 check_saas_permission。"""

    def setUp(self):
        self.project = Project.objects.create(
            name="InvoicePermCheckProject",
        )

    def _make_request(self):
        return APIRequestFactory().post(
            "/v1/invoice",
            {},
            format="json",
            HTTP_XC_APPID=self.project.appid,
        )

    def _make_serializer_stub(self):
        return SimpleNamespace(
            is_valid=Mock(return_value=True),
            validated_data={
                "out_no": "perm-inv-order",
                "title": "PermCheck Invoice",
                "currency": "USD",
                "amount": Decimal("10"),
                "methods": {},
                "duration": 10,
                "return_url": "",
            },
            errors={},
        )

    @patch("invoices.viewsets.check_saas_permission")
    def test_create_calls_permission_check_with_correct_args(self, mock_check):
        """账单创建时只校验 invoice 账号状态。"""
        serializer_stub = self._make_serializer_stub()

        with (
            patch.object(
                InvoiceViewSet, "get_serializer", return_value=serializer_stub
            ),
            patch(
                "invoices.viewsets.InvoiceService.finalize_methods",
                return_value=serializer_stub.validated_data["methods"],
            ),
            patch(
                "invoices.viewsets.Invoice.objects.create",
                return_value=Mock(
                    sys_no="inv-0001",
                    out_no="perm-inv-order",
                    project=self.project,
                    status="waiting",
                ),
            ),
            patch("invoices.viewsets.InvoiceService.initialize_invoice"),
            patch(
                "invoices.viewsets.InvoiceDisplaySerializer",
                return_value=Mock(data={}),
            ),
        ):
            InvoiceViewSet.as_view({"post": "create"})(self._make_request())

        mock_check.assert_called_once_with(
            appid=self.project.appid,
            action="invoice",
        )

    @patch("invoices.viewsets.check_saas_permission")
    def test_create_relies_on_finalized_methods_without_per_method_recheck(
        self,
        mock_check,
    ):
        """创建阶段 methods 已由 available_methods 收敛，不再逐项重复复检。"""
        serializer_stub = self._make_serializer_stub()
        serializer_stub.validated_data["methods"] = {
            "USDT": ["ethereum-mainnet", "bsc-mainnet"],
            "USDC": ["ethereum-mainnet"],
        }

        with (
            patch.object(
                InvoiceViewSet, "get_serializer", return_value=serializer_stub
            ),
            patch(
                "invoices.viewsets.InvoiceService.finalize_methods",
                return_value=serializer_stub.validated_data["methods"],
            ),
            patch(
                "invoices.viewsets.Invoice.objects.create",
                return_value=Mock(
                    sys_no="inv-0002",
                    out_no="perm-inv-order",
                    project=self.project,
                    status="waiting",
                ),
            ),
            patch("invoices.viewsets.InvoiceService.initialize_invoice"),
            patch(
                "invoices.viewsets.InvoiceDisplaySerializer",
                return_value=Mock(data={}),
            ),
        ):
            InvoiceViewSet.as_view({"post": "create"})(self._make_request())

        mock_check.assert_called_once_with(
            appid=self.project.appid,
            action="invoice",
        )

    @patch("invoices.viewsets.check_saas_permission")
    def test_select_method_does_not_recheck_invoice_account_status(self, mock_check):
        """支付页选择支付方式不复检 SaaS 权限，已创建账单应继续可付款。"""
        invoice = Mock(
            sys_no="inv-0002",
            status=InvoiceStatus.WAITING,
            transfer_id=None,
            expires_at=timezone.now() + timedelta(minutes=10),
            methods={"USDT": ["ethereum-mainnet"]},
            project=Mock(appid=self.project.appid),
        )
        serializer_stub = SimpleNamespace(
            is_valid=Mock(return_value=True),
            validated_data={"crypto": "USDT", "chain": "ethereum-mainnet"},
            errors={},
        )
        crypto = Mock(symbol="USDT")
        chain = Mock(code="ethereum-mainnet")

        with (
            patch.object(
                InvoiceViewSet, "get_serializer", return_value=serializer_stub
            ),
            patch.object(InvoiceViewSet, "get_object", return_value=invoice),
            patch("invoices.viewsets.CryptoService.get_by_symbol", return_value=crypto),
            patch("invoices.viewsets.ChainService.get_by_code", return_value=chain),
            patch(
                "invoices.viewsets.InvoicePublicSerializer",
                return_value=Mock(data={}),
            ),
            patch("invoices.viewsets.cache") as cache_mock,
        ):
            InvoiceViewSet.as_view({"post": "select_method"})(
                APIRequestFactory().post(
                    "/v1/invoice/inv-0002/select-method",
                    {"crypto": "USDT", "chain": "ethereum-mainnet"},
                    format="json",
                    HTTP_XC_APPID=self.project.appid,
                ),
                sys_no="inv-0002",
            )

        mock_check.assert_not_called()
        invoice.select_method.assert_called_once_with(crypto, chain)
        cache_mock.delete.assert_called_once_with(
            invoice_public_cache_key(invoice.sys_no)
        )

    @patch("invoices.viewsets.check_saas_permission")
    def test_select_method_rejects_observed_invoice(self, mock_check):
        """Transfer 已绑定后账单仍是 WAITING,但不再允许重选支付方式。"""
        invoice = Mock(
            sys_no="inv-0002",
            status=InvoiceStatus.WAITING,
            transfer_id=123,
            expires_at=timezone.now() + timedelta(minutes=10),
            methods={"USDT": ["ethereum-mainnet"]},
            project=Mock(appid=self.project.appid),
        )
        serializer_stub = SimpleNamespace(
            is_valid=Mock(return_value=True),
            validated_data={"crypto": "USDT", "chain": "ethereum-mainnet"},
            errors={},
        )

        with (
            patch.object(
                InvoiceViewSet, "get_serializer", return_value=serializer_stub
            ),
            patch.object(InvoiceViewSet, "get_object", return_value=invoice),
        ):
            response = InvoiceViewSet.as_view({"post": "select_method"})(
                APIRequestFactory().post(
                    "/v1/invoice/inv-0002/select-method",
                    {"crypto": "USDT", "chain": "ethereum-mainnet"},
                    format="json",
                    HTTP_XC_APPID=self.project.appid,
                ),
                sys_no="inv-0002",
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], ErrorCode.INVALID_INVOICE_STATUS.code)
        mock_check.assert_not_called()

    @patch("invoices.viewsets.check_saas_permission")
    def test_create_blocked_when_account_frozen(self, mock_check):
        """账户冻结时，充值账单创建应返回 403。"""

        mock_check.side_effect = APIError(ErrorCode.ACCOUNT_FROZEN)

        response = InvoiceViewSet.as_view({"post": "create"})(self._make_request())

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], ErrorCode.ACCOUNT_FROZEN.code)


class InvoiceSelectForUpdateLockScopeTests(InvoicePaymentSelectionTests):
    """select_for_update(of=("self",)) 回归测试。

    高并发压测时，三处 `select_for_update().select_related("project")`
    会让 PostgreSQL 把 join 中的 projects_project / currencies_crypto 父行也锁成
    FOR UPDATE，与并发 INSERT/UPDATE 子表自动加的 FK FOR KEY SHARE 互斥，引发
    `OperationalError: deadlock detected`。修复后必须显式 `of=("self",)`，仅锁
    主表本行。这里通过捕获实际 SQL，断言锁子句不再触及任何父表。
    """

    def _for_update_tails(self, captured):
        # 每条 FOR UPDATE 语句的锁子句尾部，用来检查 `OF ...` 范围。
        tails = []
        for query in captured.captured_queries:
            sql = query["sql"]
            if "FOR UPDATE" not in sql:
                continue
            tails.append(sql[sql.rindex("FOR UPDATE") :])
        return tails

    def _assert_lock_scope_is_self_only(self, tails):
        self.assertTrue(
            tails,
            "应至少触发一次 SELECT ... FOR UPDATE 行锁",
        )
        for tail in tails:
            # 不带 OF 子句 = 锁所有 JOIN 表的行，正是死锁根因。
            self.assertIn(
                " OF ",
                tail,
                f"select_for_update 必须带 of=(...) 限定主表: {tail}",
            )
            for parent_table in (
                '"projects_project"',
                '"currencies_crypto"',
                '"chains_chain"',
            ):
                self.assertNotIn(
                    parent_table,
                    tail,
                    f"父表 {parent_table} 不应出现在 FOR UPDATE 子句中: {tail}",
                )

    def test_try_match_invoice_locks_only_self_rows(self):
        invoice = self.create_invoice(out_no="lock-scope-match")
        invoice.select_method(self.crypto, self.chain_a)
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )

        with CaptureQueriesContext(connection) as captured:
            InvoiceService.try_match_invoice(transfer)

        self._assert_lock_scope_is_self_only(self._for_update_tails(captured))

    def test_confirm_invoice_locks_only_self_rows(self):
        invoice = self.create_invoice(out_no="lock-scope-confirm")
        invoice.select_method(self.crypto, self.chain_a)
        transfer = self.create_transfer(
            chain=self.chain_a,
            pay_amount=invoice.pay_amount,
            pay_address=invoice.pay_address,
        )
        InvoiceService.try_match_invoice(transfer)
        Transfer.objects.filter(pk=transfer.pk).update(status=TransferStatus.CONFIRMED)
        invoice.refresh_from_db()

        with CaptureQueriesContext(connection) as captured:
            InvoiceService.confirm_invoice(invoice)

        self._assert_lock_scope_is_self_only(self._for_update_tails(captured))


class InvoiceVaultSlotPaymentTest(TestCase, InvoiceTestMixin):
    def setUp(self):
        self.setup_base_fixtures()

    def set_invoice_vault_slot_limit(self, limit: int) -> None:
        cache.delete(SYSTEM_SETTINGS_CACHE_KEY)
        self.addCleanup(cache.delete, SYSTEM_SETTINGS_CACHE_KEY)
        SystemSettings.objects.create(
            invoice_vault_slot_limit_per_project_chain=limit,
        )

    def _make_minimal_invoice(self):
        return self.create_test_invoice(out_no="billing-mode-test")

    def _set_invoice_payment(
        self,
        invoice: Invoice,
        *,
        crypto: Crypto,
        chain: Chain,
        pay_address: str,
        pay_amount: Decimal,
    ) -> None:
        Invoice.objects.filter(pk=invoice.pk).update(
            crypto=crypto,
            chain=chain,
            pay_address=pay_address,
            pay_amount=pay_amount,
        )
        invoice.refresh_from_db()

    def test_contract_slot_uses_project_vault(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F01"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        invoice = self.create_test_invoice(
            out_no="contract-vault-source",
        )

        pay_address, pay_amount = invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )
        slot = VaultSlot.objects.get(
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            chain=self.chain,
        )

        self.assertEqual(pay_address, slot.address)
        self.assertEqual(pay_amount, Decimal("10"))

    def test_contract_slot_creates_invoice_vault_slot_with_index_without_customer(
        self,
    ):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F02"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        invoice = self.create_test_invoice(
            out_no="contract-slot-row",
        )

        with self.captureOnCommitCallbacks(execute=False):
            pay_address, pay_amount = invoice._allocate_contract_slot(
                self.crypto,
                self.chain,
                Decimal("10"),
            )

        slot = VaultSlot.objects.get(
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            chain=self.chain,
        )
        self.assertIsNone(slot.customer_id)
        self.assertEqual(slot.address, pay_address)
        self.assertEqual(pay_amount, Decimal("10"))

    def test_contract_slot_selection_returns_invoice_vault_slot_payment(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F12"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        invoice = self.create_test_invoice(
            out_no="contract-slot-object",
        )

        with self.captureOnCommitCallbacks(execute=False):
            pay_address, pay_amount = invoice._allocate_contract_slot(
                self.crypto,
                self.chain,
                Decimal("10"),
            )

        slot = VaultSlot.objects.get(address=pay_address, chain=self.chain)
        self.assertEqual(slot.project, self.project)
        self.assertEqual(slot.chain, self.chain)
        self.assertEqual(slot.usage, VaultSlotUsage.INVOICE)
        self.assertEqual(pay_amount, Decimal("10"))

    def test_reusing_undeployed_contract_slot_does_not_schedule_deploy_for_token(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F16"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        slot = VaultSlot.objects.create(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A16"
            ),
            salt=b"\x16" * 32,
        )
        invoice = self.create_test_invoice(out_no="contract-token-lazy-deploy")

        with patch("chains.vault_slots.schedule_deploy") as schedule_deploy:
            selected_address, selected_amount = invoice._allocate_contract_slot(
                self.crypto,
                self.chain,
                Decimal("10"),
            )

        self.assertEqual(selected_address, slot.address)
        self.assertEqual(selected_amount, Decimal("10"))
        self.assertEqual(queued_args("chains.schedule_vault_slot_deploy"), [])
        schedule_deploy.assert_not_called()

    def test_reusing_undeployed_contract_slot_delays_deploy_task_for_native(self):
        """复用未部署的 EVM 原生币槽位：在下单事务内入队部署调度，不在请求线程同步部署。

        同步 schedule_deploy 会在请求线程内联链上 RPC 并抢热钱包行锁，节点抖动时把
        已落库的下单打成 500。
        """
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F17"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        slot = VaultSlot.objects.create(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A17"
            ),
            salt=b"\x17" * 32,
        )
        invoice = self.create_test_invoice(out_no="contract-native-predeploy")

        with patch("chains.vault_slots.schedule_deploy") as schedule_deploy:
            selected_address, selected_amount = invoice._allocate_contract_slot(
                self.chain.native_coin,
                self.chain,
                Decimal("10"),
            )

        self.assertEqual(selected_address, slot.address)
        self.assertEqual(selected_amount, Decimal("10"))
        self.assertEqual(
            queued_args("chains.schedule_vault_slot_deploy"), [{"slot_pk": slot.pk}]
        )
        schedule_deploy.assert_not_called()
        self.assertEqual(slot.invoice_index, 0)
        self.assertIsNone(slot.customer_id)
        self.assertEqual(slot.project.evm_vault, vault_address)

    def test_undeployed_native_contract_slot_not_reused_when_amount_differs(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F18"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        native_crypto = self.chain.native_coin
        first_invoice = self.create_test_invoice(out_no="contract-native-first")

        with self.captureOnCommitCallbacks(execute=False):
            first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
                native_crypto,
                self.chain,
                Decimal("10"),
            )
        self._set_invoice_payment(
            first_invoice,
            crypto=native_crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )
        first_slot = VaultSlot.objects.get(address=first_pay_address, chain=self.chain)
        self.assertFalse(first_slot.is_deployed)

        second_invoice = self.create_test_invoice(out_no="contract-native-second")
        with self.captureOnCommitCallbacks(execute=False):
            second_pay_address, _ = second_invoice._allocate_contract_slot(
                native_crypto,
                self.chain,
                Decimal("10.00000001"),
            )

        self.assertNotEqual(second_pay_address, first_pay_address)
        second_slot = VaultSlot.objects.get(
            address=second_pay_address, chain=self.chain
        )
        self.assertEqual(second_slot.invoice_index, first_slot.invoice_index + 1)
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            2,
        )

    def test_undeployed_native_contract_slot_not_reused_for_expired_invoice(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F19"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        native_crypto = self.chain.native_coin
        first_invoice = self.create_test_invoice(
            out_no="contract-native-expired-first",
            status=InvoiceStatus.EXPIRED,
            expires_at=timezone.now() - timedelta(minutes=1),
        )

        with self.captureOnCommitCallbacks(execute=False):
            first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
                native_crypto,
                self.chain,
                Decimal("10"),
            )
        self._set_invoice_payment(
            first_invoice,
            crypto=native_crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )

        second_invoice = self.create_test_invoice(
            out_no="contract-native-expired-second",
        )
        with self.captureOnCommitCallbacks(execute=False):
            second_pay_address, _ = second_invoice._allocate_contract_slot(
                native_crypto,
                self.chain,
                Decimal("10.00000001"),
            )

        self.assertNotEqual(second_pay_address, first_pay_address)

    def test_deployed_native_contract_slot_reuses_when_amount_differs(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F20"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        native_crypto = self.chain.native_coin
        first_invoice = self.create_test_invoice(
            out_no="contract-native-deployed-first",
        )

        with self.captureOnCommitCallbacks(execute=False):
            first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
                native_crypto,
                self.chain,
                Decimal("10"),
            )
        self._set_invoice_payment(
            first_invoice,
            crypto=native_crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )
        VaultSlot.objects.filter(address=first_pay_address, chain=self.chain).update(
            is_deployed=True
        )

        second_invoice = self.create_test_invoice(
            out_no="contract-native-deployed-second",
        )
        with self.captureOnCommitCallbacks(execute=False):
            second_pay_address, _ = second_invoice._allocate_contract_slot(
                native_crypto,
                self.chain,
                Decimal("10.00000001"),
            )

        self.assertEqual(second_pay_address, first_pay_address)
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            1,
        )

    def test_contract_slot_reuses_slot_when_existing_invoice_expired(self):
        # 旧账单已被过期任务翻成 EXPIRED 后，其 (pay_address, pay_amount) 组合脱离
        # uniq_invoice_active_payment 约束（约束只覆盖 status=WAITING），新合约账单
        # 可以安全复用同一 VaultSlot 地址。
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F03"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        first_invoice = self.create_test_invoice(
            out_no="contract-reuse-first",
            status=InvoiceStatus.EXPIRED,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )
        self._set_invoice_payment(
            first_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )
        second_invoice = self.create_test_invoice(
            out_no="contract-reuse-second",
        )

        second_pay_address, _ = second_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )

        self.assertEqual(second_pay_address, first_pay_address)
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            1,
        )

    def test_contract_slot_not_reused_when_existing_invoice_waiting_but_expired(self):
        # 回归：旧账单已过 expires_at 但状态仍是 WAITING（过期任务尚未翻转）时，
        # uniq_invoice_active_payment 约束仍锁着其 (pay_address, pay_amount) 组合。
        # 占用判定必须只看 status=WAITING、不看 expires_at，否则复用同一槽位会在后续
        # _set_current_payment 命中约束、陷入 IntegrityError 重试死循环。
        # 正确行为：改用下一个 invoice_index 的新 VaultSlot。
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F05"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        first_invoice = self.create_test_invoice(
            out_no="contract-waiting-expired-first",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )
        self._set_invoice_payment(
            first_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )
        # first_invoice 仍是默认 WAITING，只是 expires_at 已过——典型的"过期未翻转"窗口。
        self.assertEqual(first_invoice.status, InvoiceStatus.WAITING)

        second_invoice = self.create_test_invoice(
            out_no="contract-waiting-expired-second",
        )
        second_pay_address, _ = second_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )

        self.assertNotEqual(second_pay_address, first_pay_address)
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            2,
        )

    def test_contract_slot_reuses_existing_slot_when_amount_differs(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F13"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        first_invoice = self.create_test_invoice(
            out_no="contract-reuse-amount-first",
        )
        first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )
        self._set_invoice_payment(
            first_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )
        second_invoice = self.create_test_invoice(
            out_no="contract-reuse-amount-second",
        )

        second_pay_address, _ = second_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10.00000001"),
        )

        self.assertEqual(second_pay_address, first_pay_address)
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            1,
        )

    def test_contract_slot_reuses_existing_slot_when_crypto_differs(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F14"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        other_crypto = Crypto.objects.create(
            name="USD Coin Contract",
            symbol="USDCC",
            prices={"USD": "1"},
            coingecko_id="usdc-contract-slot",
        )
        first_invoice = self.create_test_invoice(
            out_no="contract-reuse-crypto-first",
        )
        first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )
        self._set_invoice_payment(
            first_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )
        second_invoice = self.create_test_invoice(
            out_no="contract-reuse-crypto-second",
        )

        second_pay_address, _ = second_invoice._allocate_contract_slot(
            other_crypto,
            self.chain,
            Decimal("10"),
        )

        self.assertEqual(second_pay_address, first_pay_address)
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            1,
        )

    def test_contract_slot_creates_next_index_when_existing_payment_overlaps(self):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F04"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        first_invoice = self.create_test_invoice(
            out_no="contract-overlap-first",
        )
        first_pay_address, first_pay_amount = first_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )
        self._set_invoice_payment(
            first_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=first_pay_address,
            pay_amount=first_pay_amount,
        )
        second_invoice = self.create_test_invoice(
            out_no="contract-overlap-second",
        )

        second_pay_address, _ = second_invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )

        self.assertNotEqual(second_pay_address, first_pay_address)
        second_slot = VaultSlot.objects.get(
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            chain=self.chain,
            invoice_index=1,
        )
        self.assertEqual(second_pay_address, second_slot.address)
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            2,
        )

    def test_select_method_contract_retries_and_reselects_slot_after_integrity_error(
        self,
    ):
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F15"
        )
        self.project.evm_vault = vault_address
        self.project.evm_invoice_receiving_mode = InvoiceReceivingMode.VaultSlot
        self.project.tron_invoice_receiving_mode = InvoiceReceivingMode.VaultSlot
        self.project.save(
            update_fields=[
                "evm_vault",
                "evm_invoice_receiving_mode",
                "tron_invoice_receiving_mode",
            ]
        )
        invoice = self.create_test_invoice(
            out_no="contract-retry-reselect",
        )
        with self.captureOnCommitCallbacks(execute=False):
            ensure_invoice_address(
                project=self.project,
                chain=self.chain,
                invoice_index=0,
                crypto=self.crypto,
            )
            ensure_invoice_address(
                project=self.project,
                chain=self.chain,
                invoice_index=1,
                crypto=self.crypto,
            )
        slot0 = VaultSlot.objects.get(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
        )
        slot1 = VaultSlot.objects.get(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=1,
        )
        original_set_current_payment = invoice._set_current_payment

        def set_current_payment_with_first_conflict(*args, **kwargs):
            if set_current_payment_with_first_conflict.calls == 0:
                set_current_payment_with_first_conflict.calls += 1
                raise IntegrityError("simulated active payment conflict")
            set_current_payment_with_first_conflict.calls += 1
            return original_set_current_payment(*args, **kwargs)

        set_current_payment_with_first_conflict.calls = 0

        with (
            patch.object(
                invoice,
                "_allocate_contract_slot",
                side_effect=[
                    (slot0.address, Decimal("10")),
                    (slot1.address, Decimal("10")),
                ],
            ) as allocate_slot,
            patch.object(
                invoice,
                "_set_current_payment",
                side_effect=set_current_payment_with_first_conflict,
            ) as update_mock,
        ):
            invoice.select_method(self.crypto, self.chain)

        invoice.refresh_from_db()
        self.assertEqual(allocate_slot.call_count, 2)
        self.assertEqual(update_mock.call_count, 2)
        self.assertEqual(invoice.pay_address, slot1.address)

    def test_contract_slot_rejects_project_without_vault(self):
        invoice = self.create_test_invoice(
            out_no="contract-vault-missing",
        )

        with self.assertRaises(Invoice.InvoiceAllocationError):
            invoice._allocate_contract_slot(self.crypto, self.chain, Decimal("10"))

    def test_contract_slot_reuses_existing_slot_after_limit_reached(self):
        self.set_invoice_vault_slot_limit(1)
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F21"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        slot = VaultSlot.objects.create(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A21"
            ),
            salt=b"\x21" * 32,
        )
        invoice = self.create_test_invoice(out_no="contract-limit-reuse")

        pay_address, pay_amount = invoice._allocate_contract_slot(
            self.crypto,
            self.chain,
            Decimal("10"),
        )

        self.assertEqual(pay_address, slot.address)
        self.assertEqual(pay_amount, Decimal("10"))
        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            1,
        )

    def test_contract_slot_rejects_new_slot_after_system_limit_reached(self):
        self.set_invoice_vault_slot_limit(1)
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F22"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        slot = VaultSlot.objects.create(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A22"
            ),
            salt=b"\x22" * 32,
        )
        occupying_invoice = self.create_test_invoice(
            out_no="contract-limit-system-occupy"
        )
        self._set_invoice_payment(
            occupying_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=slot.address,
            pay_amount=Decimal("10"),
        )
        invoice = self.create_test_invoice(out_no="contract-limit-system-new")

        with self.assertRaises(Invoice.InvoiceAllocationError):
            invoice._allocate_contract_slot(self.crypto, self.chain, Decimal("10"))

        self.assertEqual(
            VaultSlot.objects.filter(
                project=self.project,
                usage=VaultSlotUsage.INVOICE,
                chain=self.chain,
            ).count(),
            1,
        )

    @override_settings(
        IS_SAAS=True,
        SAAS_API_TOKEN="xcash-saas-token",
        SAAS_CALLBACK_URL="http://saas",
    )
    def test_contract_slot_uses_saas_limit_before_system_settings(self):
        self.set_invoice_vault_slot_limit(10)
        permission_key = f"saas:permission:{self.project.appid}"
        cache.set(
            permission_key,
            {
                "frozen": False,
                "max_invoice_vault_slots_per_chain": 1,
                "_fetched_at": timezone.now().timestamp(),
            },
            None,
        )
        self.addCleanup(cache.delete, permission_key)
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F23"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        slot = VaultSlot.objects.create(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A23"
            ),
            salt=b"\x23" * 32,
        )
        occupying_invoice = self.create_test_invoice(
            out_no="contract-limit-saas-occupy"
        )
        self._set_invoice_payment(
            occupying_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=slot.address,
            pay_amount=Decimal("10"),
        )
        invoice = self.create_test_invoice(out_no="contract-limit-saas-new")

        with self.assertRaises(Invoice.InvoiceAllocationError):
            invoice._allocate_contract_slot(self.crypto, self.chain, Decimal("10"))

    @override_settings(
        IS_SAAS=True,
        SAAS_API_TOKEN="xcash-saas-token",
        SAAS_CALLBACK_URL="http://saas",
    )
    def test_contract_slot_missing_saas_limit_falls_back_to_system_settings(self):
        self.set_invoice_vault_slot_limit(1)
        permission_key = f"saas:permission:{self.project.appid}"
        cache.set(
            permission_key,
            {
                "frozen": False,
                "_fetched_at": timezone.now().timestamp(),
            },
            None,
        )
        self.addCleanup(cache.delete, permission_key)
        vault_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000F24"
        )
        self.project.evm_vault = vault_address
        self.project.save(update_fields=["evm_vault"])
        slot = VaultSlot.objects.create(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000A24"
            ),
            salt=b"\x24" * 32,
        )
        occupying_invoice = self.create_test_invoice(
            out_no="contract-limit-saas-fallback-occupy"
        )
        self._set_invoice_payment(
            occupying_invoice,
            crypto=self.crypto,
            chain=self.chain,
            pay_address=slot.address,
            pay_amount=Decimal("10"),
        )
        invoice = self.create_test_invoice(out_no="contract-limit-saas-fallback-new")

        with self.assertRaises(Invoice.InvoiceAllocationError):
            invoice._allocate_contract_slot(self.crypto, self.chain, Decimal("10"))


class TryMatchContractInvoiceTest(TestCase, InvoiceTestMixin):
    def setUp(self):
        self.setup_base_fixtures(
            username="contract-match-merchant",
            project_name="ContractMatchProject",
            crypto_symbol="USDTMAT",
            chain_name=ChainCode.Polygon,
        )
        self.invoice = self.create_test_invoice(
            out_no="contract-match-order",
            amount=Decimal("100"),
        )
        self.slot_address = Web3.to_checksum_address(
            "0x00000000000000000000000000000000000000ce"
        )
        Invoice.objects.filter(pk=self.invoice.pk).update(
            crypto=self.crypto,
            chain=self.chain,
            pay_address=self.slot_address,
            pay_amount=Decimal("100"),
        )
        self.invoice.refresh_from_db()
        VaultSlot.objects.create(
            project=self.project,
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.slot_address,
            salt=b"\x11" * 32,
        )

    def _make_transfer(self, amount: Decimal) -> Transfer:
        now = timezone.now()
        return Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash=f"0x{self.chain.chain_id:08x}{int(now.timestamp() * 1000000):056x}",
            crypto=self.crypto,
            from_address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000b2"
            ),
            to_address=self.slot_address,
            value=Decimal(amount * Decimal("100000000")),
            amount=amount,
            timestamp=int(now.timestamp()),
            datetime=now,
        )

    def test_matches_when_transfer_amount_equals_pay_amount(self):
        transfer = self._make_transfer(Decimal("100"))

        matched = InvoiceService.try_match_invoice(transfer)

        self.assertTrue(matched)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.WAITING)
        self.assertEqual(self.invoice.transfer_id, transfer.pk)

    def test_does_not_match_when_transfer_amount_greater_than_pay_amount(self):
        transfer = self._make_transfer(Decimal("150"))

        matched = InvoiceService.try_match_invoice(transfer)

        self.assertFalse(matched)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.WAITING)

    def test_contract_match_uses_exact_amount_when_slot_is_shared(self):
        newer_invoice = self.create_test_invoice(
            out_no="contract-match-newer",
            amount=Decimal("150"),
        )
        Invoice.objects.filter(pk=newer_invoice.pk).update(
            crypto=self.crypto,
            chain=self.chain,
            pay_address=self.slot_address,
            pay_amount=Decimal("150"),
        )

        transfer = self._make_transfer(Decimal("100"))

        matched = InvoiceService.try_match_invoice(transfer)

        self.assertTrue(matched)
        self.invoice.refresh_from_db()
        newer_invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.WAITING)
        self.assertEqual(self.invoice.transfer_id, transfer.pk)
        self.assertEqual(newer_invoice.status, InvoiceStatus.WAITING)

    @patch("invoices.service.InvoiceService.schedule_collect_for_invoice")
    @patch("invoices.service.send_saas_callback")
    @patch("invoices.service.WebhookService.create_event")
    def test_confirm_contract_invoice_schedules_erc20_slot_collection(
        self,
        _create_event_mock,
        _send_saas_callback_mock,
        schedule_collect_mock,
    ):
        transfer = self._make_transfer(Decimal("100"))
        InvoiceService.try_match_invoice(transfer)
        Transfer.objects.filter(pk=transfer.pk).update(status=TransferStatus.CONFIRMED)
        self.invoice.refresh_from_db()

        InvoiceService.confirm_invoice(self.invoice)

        schedule_collect_mock.assert_called_once_with(self.invoice.pk)

    def test_does_not_match_when_transfer_amount_less_than_pay_amount(self):
        transfer = self._make_transfer(Decimal("99.99"))

        matched = InvoiceService.try_match_invoice(transfer)

        self.assertFalse(matched)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.WAITING)


class InvoicePaymentUriTests(InvoiceTestMixin, TestCase):
    """InvoiceService.build_payment_uri 的 EIP-681 编码行为。

    覆盖金额→最小单位换算、chainId/合约地址编码、原生币与代币两种形态，
    以及精度溢出、非 EVM 链、未分配支付指引时的安全降级（返回 None）。
    """

    PAY_ADDRESS = Web3.to_checksum_address("0x00000000000000000000000000000000000000d1")

    def setUp(self):
        # USDT @ Ethereum，decimals=6，chainId=1。
        self.setup_base_fixtures()

    def make_invoice(self, *, crypto, chain, pay_amount, out_no="uri-order"):
        return self.create_test_invoice(
            out_no=out_no,
            crypto=crypto,
            chain=chain,
            pay_address=self.PAY_ADDRESS,
            pay_amount=pay_amount,
        )

    def test_erc20_token_uri_encodes_contract_recipient_and_base_units(self):
        # 代币：target 是合约地址，/transfer 携带收款地址与最小单位金额。
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=self.chain,
            pay_amount=Decimal("12.34"),
        )
        contract = self.crypto.address(self.chain)
        self.assertEqual(
            InvoiceService.build_payment_uri(invoice),
            f"ethereum:{contract}@1/transfer"
            f"?address={self.PAY_ADDRESS}&uint256=12340000",
        )

    def test_native_coin_uri_encodes_value_in_wei(self):
        # 原生币：target 即收款地址，金额走 value（18 位精度 → wei）。
        # Ethereum 链的原生币（ETH）在建链链路中已自动登记，复用之，
        # 避免与自动创建的 Crypto/部署撞 unique 约束。
        eth = self.chain.native_coin
        CryptoOnChain.objects.get_or_create(
            crypto=eth,
            chain=self.chain,
            defaults={"address": "", "decimals": 18},
        )
        invoice = self.make_invoice(
            crypto=eth,
            chain=self.chain,
            pay_amount=Decimal("0.05"),
            out_no="native-uri",
        )
        self.assertEqual(
            InvoiceService.build_payment_uri(invoice),
            f"ethereum:{self.PAY_ADDRESS}@1?value=50000000000000000",
        )

    def test_chain_id_comes_from_chain_not_hardcoded(self):
        # 换到 BSC（chainId=56，decimals=18）验证 chainId 与精度均取自链上币种记录。
        bsc = create_active_evm_test_chain(code=ChainCode.BSC)
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=bsc,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000e2"
            ),
            decimals=18,
        )
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=bsc,
            pay_amount=Decimal("1.5"),
            out_no="bsc-uri",
        )
        contract = self.crypto.address(bsc)
        self.assertEqual(
            InvoiceService.build_payment_uri(invoice),
            f"ethereum:{contract}@56/transfer"
            f"?address={self.PAY_ADDRESS}&uint256=1500000000000000000",
        )

    def test_precision_beyond_chain_decimals_returns_none(self):
        # USDT 链上 6 位精度，7 位报价无法精确编码 → 降级 None，绝不截断金额。
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=self.chain,
            pay_amount=Decimal("0.1234567"),
        )
        self.assertIsNone(InvoiceService.build_payment_uri(invoice))

    def test_non_evm_chain_returns_none(self):
        # Tron 无跨钱包 URI 标准（chain_id 为 None）→ 不生成结构化 URI。
        tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="http://tron.invalid",
            tron_api_key="tron-key",
            active=True,
        )
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=tron_chain,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=tron_chain,
            pay_amount=Decimal("12.34"),
            out_no="tron-uri",
        )
        self.assertIsNone(InvoiceService.build_payment_uri(invoice))

    def test_unallocated_invoice_returns_none(self):
        # 尚未选择支付方式（无 crypto/chain/pay_address/pay_amount）时不生成 URI。
        invoice = self.create_test_invoice(out_no="unallocated-uri")
        self.assertIsNone(InvoiceService.build_payment_uri(invoice))


class InvoiceEvmWalletPaymentTests(InvoiceTestMixin, TestCase):
    """InvoiceService.build_evm_wallet_payment 的注入式钱包一键支付参数编码行为。

    覆盖原生币 value/data、代币 ERC-20 transfer calldata 的精确编码，以及精度
    溢出、非 EVM 链、未分配支付指引时的安全降级（返回 None）。金额换算与 calldata
    编码属核心逻辑：编错会导致钱包按错误金额/收款人发交易，必须断言到字节。
    """

    PAY_ADDRESS = Web3.to_checksum_address("0x00000000000000000000000000000000000000d1")

    def setUp(self):
        # USDT @ Ethereum，decimals=6，chainId=1。
        self.setup_base_fixtures()

    def make_invoice(self, *, crypto, chain, pay_amount, out_no="evm-pay-order"):
        return self.create_test_invoice(
            out_no=out_no,
            crypto=crypto,
            chain=chain,
            pay_address=self.PAY_ADDRESS,
            pay_amount=pay_amount,
        )

    def test_native_coin_value_is_hex_wei_and_data_is_none(self):
        # 原生币：to 为收款地址、value 为 hex(金额×10^decimals) wei、data 为 None。
        eth = self.chain.native_coin
        CryptoOnChain.objects.get_or_create(
            crypto=eth,
            chain=self.chain,
            defaults={"address": "", "decimals": 18},
        )
        invoice = self.make_invoice(
            crypto=eth,
            chain=self.chain,
            pay_amount=Decimal("0.05"),
            out_no="native-evm-pay",
        )

        payload = InvoiceService.build_evm_wallet_payment(invoice)

        self.assertEqual(payload["chain_id"], 1)
        self.assertEqual(payload["to"], self.PAY_ADDRESS)
        # 0.05 ETH = 5 * 10^16 wei = hex(50000000000000000)。
        self.assertEqual(payload["value"], hex(50000000000000000))
        self.assertIsNone(payload["data"])

    def test_erc20_token_encodes_transfer_calldata(self):
        # 代币：to 为合约地址、value 为 "0x0"、data 为 ERC-20 transfer calldata。
        # 选取能整除的金额 12.34 USDT（decimals=6 → 12340000 最小单位）手算期望值。
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=self.chain,
            pay_amount=Decimal("12.34"),
        )
        contract = self.crypto.address(self.chain)

        payload = InvoiceService.build_evm_wallet_payment(invoice)

        # 手算期望 calldata：选择器 + 左补零收款地址 + 左补零金额。
        selector = "a9059cbb"
        recipient_word = self.PAY_ADDRESS.lower().removeprefix("0x").zfill(64)
        amount_word = format(12340000, "064x")
        expected_data = "0x" + selector + recipient_word + amount_word

        self.assertEqual(payload["chain_id"], 1)
        self.assertEqual(payload["to"], contract)
        self.assertEqual(payload["value"], "0x0")
        self.assertEqual(payload["data"], expected_data)
        # calldata 总长固定：0x + 8(选择器) + 64(地址) + 64(金额) = 138 字符。
        self.assertEqual(len(payload["data"]), 138)

    def test_other_chain_native_listed_as_token_encodes_erc20_transfer(self):
        # ETH 以 BEP20 上架 BSC 时 Crypto.is_native 仍为真，但它不是 BSC 原生币；
        # 必须编码为代币 transfer，否则钱包会把同等数量的 BNB 打到收款地址。
        bsc = create_active_evm_test_chain(code=ChainCode.BSC)
        eth, _ = Crypto.objects.update_or_create(
            symbol="ETH",
            defaults={
                "name": "ETH",
                "coingecko_id": "ethereum",
                "is_native": True,
                "prices": {"USD": "3000"},
            },
        )
        cache.delete("ETH_scale")
        token = Web3.to_checksum_address("0x2170ed0880ac9a755fd29b2688956bd959f933f8")
        CryptoOnChain.objects.create(crypto=eth, chain=bsc, address=token, decimals=18)
        invoice = self.make_invoice(
            crypto=eth,
            chain=bsc,
            pay_amount=Decimal("0.05"),
            out_no="eth-on-bsc-pay",
        )

        payload = InvoiceService.build_evm_wallet_payment(invoice)

        self.assertTrue(eth.is_native)
        self.assertEqual(payload["chain_id"], 56)
        self.assertEqual(payload["to"], token)
        self.assertEqual(payload["value"], "0x0")
        self.assertEqual(payload["data"][-64:], format(5 * 10**16, "064x"))

    def test_precision_beyond_chain_decimals_returns_none(self):
        # USDT 链上 6 位精度，7 位报价无法精确编码 → 降级 None，绝不截断金额。
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=self.chain,
            pay_amount=Decimal("0.1234567"),
        )
        self.assertIsNone(InvoiceService.build_evm_wallet_payment(invoice))

    def test_non_evm_chain_returns_none(self):
        # Tron 无 chain_id，不产出注入式钱包交易参数。
        tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="http://tron.invalid",
            tron_api_key="tron-key",
            active=True,
        )
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=tron_chain,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=tron_chain,
            pay_amount=Decimal("12.34"),
            out_no="tron-evm-pay",
        )
        self.assertIsNone(InvoiceService.build_evm_wallet_payment(invoice))

    def test_unallocated_invoice_returns_none(self):
        # 尚未选择支付方式（无 chain/crypto/pay_address/pay_amount）时不产出参数。
        invoice = self.create_test_invoice(out_no="unallocated-evm-pay")
        self.assertIsNone(InvoiceService.build_evm_wallet_payment(invoice))


class InvoicePublicEvmPaymentFieldTests(InvoiceTestMixin, TestCase):
    """公开 retrieve 端点 JSON 必须含 evm_payment 键：EVM 为对象、非 EVM 为 null。"""

    PAY_ADDRESS = Web3.to_checksum_address("0x00000000000000000000000000000000000000d2")

    def setUp(self):
        self.factory = APIRequestFactory()
        self.setup_base_fixtures()

    def retrieve_response(self, sys_no: str):
        request = self.factory.get(f"/v1/invoice/{sys_no}")
        return InvoiceViewSet.as_view({"get": "retrieve"})(request, sys_no=sys_no)

    def test_retrieve_includes_evm_payment_object_for_evm_invoice(self):
        cache.clear()
        invoice = self.create_test_invoice(
            out_no="public-evm-pay",
            crypto=self.crypto,
            chain=self.chain,
            pay_address=self.PAY_ADDRESS,
            pay_amount=Decimal("12.34"),
        )

        response = self.retrieve_response(invoice.sys_no)

        self.assertEqual(response.status_code, 200)
        self.assertIn("evm_payment", response.data)
        evm_payment = response.data["evm_payment"]
        self.assertEqual(evm_payment["chain_id"], 1)
        self.assertEqual(evm_payment["to"], self.crypto.address(self.chain))
        self.assertEqual(evm_payment["value"], "0x0")
        self.assertTrue(evm_payment["data"].startswith("0xa9059cbb"))

    def test_retrieve_returns_null_evm_payment_for_tron_invoice(self):
        cache.clear()
        tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="http://tron.invalid",
            tron_api_key="tron-key",
            active=True,
        )
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=tron_chain,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )
        invoice = self.create_test_invoice(
            out_no="public-tron-pay",
            crypto=self.crypto,
            chain=tron_chain,
            pay_address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            pay_amount=Decimal("12.34"),
        )

        response = self.retrieve_response(invoice.sys_no)

        self.assertEqual(response.status_code, 200)
        self.assertIn("evm_payment", response.data)
        self.assertIsNone(response.data["evm_payment"])


class InvoiceTronWalletPaymentTests(InvoiceTestMixin, TestCase):
    """InvoiceService.build_tron_wallet_payment 的 TronLink 一键支付参数编码行为。

    覆盖原生 TRX（sun 换算）、TRC20（代币精度 + 合约地址）、主网/测试网标识，
    以及精度溢出、未分配支付指引、非 Tron 链时的安全降级（返回 None）。金额换算
    属核心逻辑：编错会导致钱包按错误金额发交易、链上扫描必然无法匹配，必须断言。
    """

    PAY_ADDRESS = "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
    USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"

    def setUp(self):
        # 复用基础 fixture 拿到 User/Project/USDT Crypto/USD 法币，链改用 Tron。
        self.setup_base_fixtures()
        self.tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="http://tron.invalid",
            tron_api_key="tron-key",
            active=True,
        )
        # Tron-USDT（TRC20），decimals=6。
        self.usdt_on_tron = CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=self.tron_chain,
            address=self.USDT_CONTRACT,
            decimals=6,
        )

    def make_invoice(self, *, crypto, chain, pay_amount, out_no="tron-pay-order"):
        return self.create_test_invoice(
            out_no=out_no,
            crypto=crypto,
            chain=chain,
            pay_address=self.PAY_ADDRESS,
            pay_amount=pay_amount,
        )

    def test_native_trx_encodes_amount_in_sun(self):
        # 原生 TRX：is_native=True、contract=None、amount 为 sun（×10^6）、带 fee_limit。
        trx = self.tron_chain.native_coin
        CryptoOnChain.objects.get_or_create(
            crypto=trx,
            chain=self.tron_chain,
            defaults={"address": "", "decimals": 6},
        )
        invoice = self.make_invoice(
            crypto=trx,
            chain=self.tron_chain,
            pay_amount=Decimal("12.34"),
            out_no="native-trx-pay",
        )

        payload = InvoiceService.build_tron_wallet_payment(invoice)

        self.assertTrue(payload["is_native"])
        self.assertEqual(payload["to"], self.PAY_ADDRESS)
        self.assertIsNone(payload["contract"])
        # 12.34 TRX = 12340000 sun。
        self.assertEqual(payload["amount"], "12340000")
        self.assertEqual(payload["fee_limit"], 100000000)
        self.assertFalse(payload["is_testnet"])

    def test_trc20_token_encodes_contract_and_amount(self):
        # TRC20：is_native=False、contract 为合约地址、amount 为代币最小单位。
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=self.tron_chain,
            pay_amount=Decimal("12.34"),
        )

        payload = InvoiceService.build_tron_wallet_payment(invoice)

        self.assertFalse(payload["is_native"])
        self.assertEqual(payload["to"], self.PAY_ADDRESS)
        self.assertEqual(payload["contract"], self.USDT_CONTRACT)
        self.assertEqual(payload["amount"], "12340000")
        self.assertEqual(payload["fee_limit"], 100000000)
        self.assertFalse(payload["is_testnet"])

    def test_other_chain_native_listed_as_trc20_encodes_contract(self):
        # ETH 以 TRC20 上架 Tron 时 Crypto.is_native 仍为真，但它不是 TRX；
        # 必须走合约 transfer，否则 TronLink 会把同等数量的 TRX 打到收款地址。
        eth, _ = Crypto.objects.update_or_create(
            symbol="ETH",
            defaults={
                "name": "ETH",
                "coingecko_id": "ethereum",
                "is_native": True,
                "prices": {"USD": "3000"},
            },
        )
        cache.delete("ETH_scale")
        contract = "TXLAQ63Xg1NAzckPwKHvzw7CSEmLMEqcdj"
        CryptoOnChain.objects.create(
            crypto=eth, chain=self.tron_chain, address=contract, decimals=18
        )
        invoice = self.make_invoice(
            crypto=eth,
            chain=self.tron_chain,
            pay_amount=Decimal("0.05"),
            out_no="eth-on-tron-pay",
        )

        payload = InvoiceService.build_tron_wallet_payment(invoice)

        self.assertTrue(eth.is_native)
        self.assertFalse(payload["is_native"])
        self.assertEqual(payload["contract"], contract)
        self.assertEqual(payload["amount"], str(5 * 10**16))

    def test_nile_testnet_invoice_sets_is_testnet_true(self):
        # Nile 测试网账单：is_testnet=True，供前端校验 TronLink 当前网络。
        nile_chain = Chain.objects.create(
            code=ChainCode.Nile,
            rpc="http://nile.invalid",
            tron_api_key="tron-key",
            active=True,
        )
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=nile_chain,
            address=self.USDT_CONTRACT,
            decimals=6,
        )
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=nile_chain,
            pay_amount=Decimal("12.34"),
            out_no="nile-trc20-pay",
        )

        payload = InvoiceService.build_tron_wallet_payment(invoice)

        self.assertTrue(payload["is_testnet"])

    def test_precision_beyond_token_decimals_returns_none(self):
        # USDT 链上 6 位精度，7 位报价无法精确换算 → 降级 None，绝不截断金额。
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=self.tron_chain,
            pay_amount=Decimal("0.1234567"),
        )
        self.assertIsNone(InvoiceService.build_tron_wallet_payment(invoice))

    def test_non_tron_chain_returns_none(self):
        # EVM 账单不产出 Tron 支付参数。
        invoice = self.make_invoice(
            crypto=self.crypto,
            chain=self.chain,
            pay_amount=Decimal("12.34"),
            out_no="evm-on-tron-builder",
        )
        self.assertIsNone(InvoiceService.build_tron_wallet_payment(invoice))

    def test_unallocated_invoice_returns_none(self):
        # 尚未选择支付方式（无 chain/crypto/pay_address/pay_amount）时不产出参数。
        invoice = self.create_test_invoice(out_no="unallocated-tron-pay")
        self.assertIsNone(InvoiceService.build_tron_wallet_payment(invoice))


class InvoicePublicTronPaymentFieldTests(InvoiceTestMixin, TestCase):
    """公开 retrieve 端点 JSON 必须同时含 evm_payment 与 tron_payment 两键，互斥共存。"""

    EVM_PAY_ADDRESS = Web3.to_checksum_address(
        "0x00000000000000000000000000000000000000d3"
    )
    TRON_PAY_ADDRESS = "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
    TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"

    def setUp(self):
        self.factory = APIRequestFactory()
        self.setup_base_fixtures()

    def retrieve_response(self, sys_no: str):
        request = self.factory.get(f"/v1/invoice/{sys_no}")
        return InvoiceViewSet.as_view({"get": "retrieve"})(request, sys_no=sys_no)

    def test_retrieve_includes_tron_payment_object_for_tron_invoice(self):
        cache.clear()
        tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="http://tron.invalid",
            tron_api_key="tron-key",
            active=True,
        )
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=tron_chain,
            address=self.TRON_USDT_CONTRACT,
            decimals=6,
        )
        invoice = self.create_test_invoice(
            out_no="public-tron-payment",
            crypto=self.crypto,
            chain=tron_chain,
            pay_address=self.TRON_PAY_ADDRESS,
            pay_amount=Decimal("12.34"),
        )

        response = self.retrieve_response(invoice.sys_no)

        self.assertEqual(response.status_code, 200)
        # Tron 账单：tron_payment 是对象、evm_payment 为 None，两键互斥共存。
        self.assertIn("tron_payment", response.data)
        self.assertIn("evm_payment", response.data)
        tron_payment = response.data["tron_payment"]
        self.assertFalse(tron_payment["is_native"])
        self.assertEqual(tron_payment["to"], self.TRON_PAY_ADDRESS)
        self.assertEqual(tron_payment["contract"], self.TRON_USDT_CONTRACT)
        self.assertEqual(tron_payment["amount"], "12340000")
        self.assertIsNone(response.data["evm_payment"])

    def test_retrieve_evm_invoice_has_both_keys_tron_null_evm_object(self):
        cache.clear()
        invoice = self.create_test_invoice(
            out_no="public-evm-with-tron-key",
            crypto=self.crypto,
            chain=self.chain,
            pay_address=self.EVM_PAY_ADDRESS,
            pay_amount=Decimal("12.34"),
        )

        response = self.retrieve_response(invoice.sys_no)

        self.assertEqual(response.status_code, 200)
        # EVM 账单：两键都在；evm_payment 是对象，tron_payment 为 None，证明互斥共存。
        self.assertIn("evm_payment", response.data)
        self.assertIn("tron_payment", response.data)
        self.assertIsNotNone(response.data["evm_payment"])
        self.assertIsNone(response.data["tron_payment"])


class InvoicePriceUnavailableTests(TestCase):
    """价格源缺该币/该法币报价时，建单与选币主链路必须 fail-soft。

    Crypto.price() 抛的是 PriceUnavailableError（直接继承 Exception，不是
    KeyError 子类）。invoices 层若按旧契约只捕 (KeyError, ValueError)，缺价会
    直接击穿成 500——而缺价并不罕见：非 USD 计价需要 USDT 对该法币的报价
    （epay 协议默认 CNY），部署冷启动首次刷价前、行情源故障期间都取不到。
    """

    def setUp(self):
        cache.clear()
        Fiat.objects.get_or_create(code="USD")
        self.fiat_cny, _ = Fiat.objects.get_or_create(code="CNY")
        self.project = Project.objects.create(name="PriceUnavailableProject")
        self.crypto = Crypto.objects.create(
            name="Tether",
            symbol="USDT",
            prices={},  # 无任何法币报价
            coingecko_id="tether-price-missing",
        )

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def test_refresh_initial_worth_keeps_default_when_price_missing(self):
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="worth-no-price",
            title="No price",
            currency=self.fiat_cny,
            amount=Decimal("100"),
            methods={},
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        # 不抛异常，worth 保持默认值。
        InvoiceService.refresh_initial_worth(invoice)

        invoice.refresh_from_db()
        self.assertEqual(invoice.worth, Decimal("0"))

    def test_auto_select_skips_when_price_missing(self):
        chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=chain,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000031"
            ),
            decimals=6,
        )
        # 必须配好收款地址，否则会先因 available_methods 为空走分配失败分支，
        # 根本到不了价格换算，这条用例就测不到它要测的东西。
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000034"
            ),
            active=True,
        )
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="auto-select-no-price",
            title="No price",
            currency=self.fiat_cny,
            amount=Decimal("100"),
            methods={"USDT": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        # 缺价时跳过自动选币，而不是让整个建单请求 500。
        InvoiceService.try_auto_select_single_method(invoice)

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, InvoiceStatus.WAITING)
        self.assertIsNone(invoice.pay_amount)

    def test_select_method_returns_api_error_not_500(self):
        chain = create_active_evm_test_chain(code=ChainCode.Ethereum)
        CryptoOnChain.objects.create(
            crypto=self.crypto,
            chain=chain,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000032"
            ),
            decimals=6,
        )
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=Web3.to_checksum_address(
                "0x0000000000000000000000000000000000000033"
            ),
            active=True,
        )
        invoice = Invoice.objects.create(
            project=self.project,
            out_no="select-no-price",
            title="No price",
            currency=self.fiat_cny,
            amount=Decimal("100"),
            methods={"USDT": [ChainCode.Ethereum]},
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        request = APIRequestFactory().post(
            f"/v1/invoice/{invoice.sys_no}/select-method",
            {"crypto": "USDT", "chain": ChainCode.Ethereum},
            format="json",
        )
        response = InvoiceViewSet.as_view({"post": "select_method"})(
            request, sys_no=invoice.sys_no
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "price unavailable")


def differ_test_address(index: int) -> str:
    return Web3.to_checksum_address(f"0x{0xD1F000 + index:040x}")


class DifferRecipientAddressMatchingTests(InvoiceTestMixin, TestCase):
    """扫链匹配：只有启用地址 + 启用项目参与入账，未完结账单例外。"""

    def setUp(self):
        self.setup_base_fixtures(project_name="DifferMatching")
        self.address = differ_test_address(1)
        self.recipient = DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=self.address,
        )

    def match(self) -> set[str]:
        from chains.registry import match_recipient_addresses

        return match_recipient_addresses(chain=self.chain, candidates={self.address})

    def create_pay_invoice(self, *, status, transfer=None) -> Invoice:
        return self.create_test_invoice(
            out_no=f"differ-match-{status}-{bool(transfer)}",
            crypto=self.crypto,
            chain=self.chain,
            pay_address=self.address,
            pay_amount=Decimal("10"),
            status=status,
            transfer=transfer,
        )

    def create_transfer(self) -> Transfer:
        now = timezone.now()
        return Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "aa" * 32,
            hash="0x" + "bb" * 32,
            event_index=0,
            crypto=self.crypto,
            from_address=differ_test_address(99),
            to_address=self.address,
            value=Decimal("10000000"),
            amount=Decimal("10"),
            timestamp=int(now.timestamp()),
            datetime=now,
        )

    def test_active_address_of_active_project_is_matched(self):
        self.assertEqual(self.match(), {self.address})

    def test_inactive_address_is_not_matched(self):
        DifferRecipientAddress.objects.filter(pk=self.recipient.pk).update(active=False)

        self.assertEqual(self.match(), set())

    def test_address_of_inactive_project_is_not_matched(self):
        Project.objects.filter(pk=self.project.pk).update(active=False)

        self.assertEqual(self.match(), set())

    def test_inactive_address_with_waiting_invoice_is_still_matched(self):
        # 账单已把该地址作为支付指引发给付款人，停用地址后付款仍须能入账。
        self.create_pay_invoice(status=InvoiceStatus.WAITING)
        DifferRecipientAddress.objects.filter(pk=self.recipient.pk).update(active=False)

        self.assertEqual(self.match(), {self.address})

    def test_inactive_project_with_expired_paid_invoice_is_still_matched(self):
        # 截止前已付款、过期后等待确认的账单，确认后仍会完成，项目停用也要继续匹配。
        self.create_pay_invoice(
            status=InvoiceStatus.EXPIRED, transfer=self.create_transfer()
        )
        Project.objects.filter(pk=self.project.pk).update(active=False)

        self.assertEqual(self.match(), {self.address})

    def test_finished_invoices_do_not_keep_inactive_address_matched(self):
        self.create_pay_invoice(
            status=InvoiceStatus.COMPLETED, transfer=self.create_transfer()
        )
        self.create_pay_invoice(status=InvoiceStatus.EXPIRED)
        DifferRecipientAddress.objects.filter(pk=self.recipient.pk).update(active=False)

        self.assertEqual(self.match(), set())

    def test_matching_uses_single_query_for_many_candidates(self):
        # 扫链热路径：候选地址再多也只发一条查询，不按地址逐个判断未完结账单。
        DifferRecipientAddress.objects.filter(pk=self.recipient.pk).update(active=False)
        candidates = {differ_test_address(i) for i in range(1, 30)}

        with CaptureQueriesContext(connection) as queries:
            matched = DifferRecipientAddress.matched_addresses_for_candidates(
                chain=self.chain, candidates=candidates
            )

        self.assertEqual(matched, set())
        self.assertEqual(len(queries), 1)


class DifferRecipientSettleableTransferTests(InvoiceTestMixin, TestCase):
    """直收地址上的转入只在可能结算账单时落库：判据不能比 try_match_invoice 更窄。"""

    def setUp(self):
        self.setup_base_fixtures(project_name="DifferSettleable")
        self.address = differ_test_address(1)
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=self.address,
        )

    def create_pay_invoice(self, **kwargs) -> Invoice:
        defaults = {
            "out_no": f"differ-settleable-{Invoice.objects.count()}",
            "crypto": self.crypto,
            "chain": self.chain,
            "pay_address": self.address,
            "pay_amount": Decimal("10.05"),
            "status": InvoiceStatus.WAITING,
        }
        return self.create_test_invoice(**(defaults | kwargs))

    def candidate(self, *, amount="10.05", tx_hash="0x" + "aa" * 32, occurred_at=None):
        return RecipientTransferCandidate(
            to_address=self.address,
            crypto_id=self.crypto.pk,
            amount=Decimal(amount),
            tx_hash=tx_hash,
            occurred_at=occurred_at or Mock(return_value=timezone.now()),
        )

    def accepted(self, *candidates) -> set[int]:
        return DifferRecipientAddress.settleable_transfer_indexes(
            chain=self.chain, transfers=list(candidates)
        )

    def bind_transfer(self, invoice: Invoice, *, tx_hash: str) -> None:
        now = timezone.now()
        invoice.transfer = Transfer.objects.create(
            chain=self.chain,
            block=1,
            block_hash="0x" + "cc" * 32,
            hash=tx_hash,
            event_index=0,
            crypto=self.crypto,
            from_address=differ_test_address(99),
            to_address=self.address,
            value=Decimal("10050000"),
            amount=Decimal("10.05"),
            timestamp=int(now.timestamp()),
            datetime=now,
        )
        invoice.save(update_fields=["transfer"])

    def test_only_exact_amount_of_waiting_invoice_is_accepted(self):
        # 精度不同但数值相等的金额（链上按 decimals 换算）同样命中；不解析区块时间。
        self.create_pay_invoice()
        exact = self.candidate(amount="10.050000")

        self.assertEqual(
            self.accepted(exact, self.candidate(amount="10.06")),
            {0},
        )
        exact.occurred_at.assert_not_called()

    def test_finished_or_otherwise_bound_invoices_do_not_accept(self):
        self.create_pay_invoice(status=InvoiceStatus.COMPLETED)
        self.bind_transfer(self.create_pay_invoice(), tx_hash="0x" + "bb" * 32)

        self.assertEqual(self.accepted(self.candidate()), set())

    def test_invoice_bound_to_same_tx_accepts_replay(self):
        # 回扫已绑定账单的那笔转账，仍须进入落库路径做幂等刷新。
        tx_hash = "0x" + "bb" * 32
        self.bind_transfer(self.create_pay_invoice(), tx_hash=tx_hash)

        self.assertEqual(self.accepted(self.candidate(tx_hash=tx_hash)), {0})

    def test_expired_invoice_judged_by_block_time(self):
        # 扫描积压后追扫：截止前付的款即使扫到时账单已过期也必须落库，截止后付的不收。
        expires_at = timezone.now() - timedelta(days=3)
        self.create_pay_invoice(status=InvoiceStatus.EXPIRED, expires_at=expires_at)
        paid_in_time = self.candidate(
            occurred_at=Mock(return_value=expires_at - timedelta(minutes=1))
        )
        paid_late = self.candidate(
            tx_hash="0x" + "dd" * 32,
            occurred_at=Mock(return_value=expires_at + timedelta(minutes=1)),
        )

        self.assertEqual(self.accepted(paid_in_time, paid_late), {0})


class DifferRecipientAddressLimitTests(TestCase):
    """每个项目的钱包直收地址数量上限（按项目计，含停用地址）。"""

    def setUp(self):
        cache.delete(SYSTEM_SETTINGS_CACHE_KEY)
        self.addCleanup(cache.delete, SYSTEM_SETTINGS_CACHE_KEY)
        self.project = Project.objects.create(name="DifferLimit")

    def add_address(self, index: int, *, project=None) -> DifferRecipientAddress:
        return DifferRecipientAddress.objects.create(
            project=project or self.project,
            chain_type=ChainType.EVM,
            address=differ_test_address(index),
        )

    def test_rejects_address_beyond_default_limit_counting_inactive(self):
        for index in range(10):
            self.add_address(index)
        DifferRecipientAddress.objects.filter(project=self.project).update(active=False)

        with self.assertRaises(DjangoValidationError) as ctx:
            self.add_address(10)

        self.assertIn("address", ctx.exception.message_dict)
        self.assertEqual(
            DifferRecipientAddress.objects.filter(project=self.project).count(), 10
        )

    def test_limit_is_per_project(self):
        other_project = Project.objects.create(name="DifferLimitOther")
        for index in range(10):
            self.add_address(index)

        self.add_address(10, project=other_project)

        self.assertEqual(
            DifferRecipientAddress.objects.filter(project=other_project).count(), 1
        )

    def test_limit_follows_runtime_setting(self):
        SystemSettings.objects.create(differ_recipient_address_limit_per_project=2)
        self.add_address(0)
        self.add_address(1)

        with self.assertRaises(DjangoValidationError):
            self.add_address(2)

    def test_updating_existing_address_at_limit_is_allowed(self):
        SystemSettings.objects.create(differ_recipient_address_limit_per_project=1)
        recipient = self.add_address(0)

        recipient.active = False
        recipient.save()

        recipient.refresh_from_db()
        self.assertFalse(recipient.active)


class DifferRecipientAddressLimitConcurrencyTests(TransactionTestCase):
    def setUp(self):
        cache.delete(SYSTEM_SETTINGS_CACHE_KEY)
        self.addCleanup(cache.delete, SYSTEM_SETTINGS_CACHE_KEY)
        SystemSettings.objects.create(differ_recipient_address_limit_per_project=1)
        self.project = Project.objects.create(name="DifferLimitRace")

    def test_concurrent_creates_cannot_exceed_limit(self):
        # 第一个新增事务插入后挂起不提交，第二个新增随后发起：必须等第一个提交后再计数
        # 并被拒；若没有项目行锁，第二个会看到“未满”而同时插入，突破上限。
        inserted = threading.Event()
        release = threading.Event()
        first_errors: list[Exception] = []
        second_errors: list[Exception] = []

        def create_first() -> None:
            close_old_connections()
            try:
                with db_transaction.atomic():
                    DifferRecipientAddress.objects.create(
                        project=self.project,
                        chain_type=ChainType.EVM,
                        address=differ_test_address(1),
                    )
                    inserted.set()
                    release.wait(timeout=10)
            except Exception as exc:  # noqa: BLE001
                first_errors.append(exc)
                inserted.set()
            finally:
                connections.close_all()

        def create_second() -> None:
            close_old_connections()
            try:
                DifferRecipientAddress.objects.create(
                    project=self.project,
                    chain_type=ChainType.EVM,
                    address=differ_test_address(2),
                )
            except Exception as exc:  # noqa: BLE001
                second_errors.append(exc)
            finally:
                connections.close_all()

        first = threading.Thread(target=create_first)
        first.start()
        self.assertTrue(inserted.wait(timeout=10))
        second = threading.Thread(target=create_second)
        second.start()
        # 给第二个新增留出时间：若没有锁互斥，它会在第一个提交前完成插入。
        time.sleep(0.5)
        release.set()
        first.join()
        second.join()

        self.assertFalse(first_errors)
        self.assertEqual(len(second_errors), 1)
        self.assertIsInstance(second_errors[0], DjangoValidationError)
        self.assertEqual(
            DifferRecipientAddress.objects.filter(project=self.project).count(), 1
        )
