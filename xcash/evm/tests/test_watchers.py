from unittest.mock import patch

from django.test import TestCase
from web3 import Web3

from chains.constants import ChainCode
from chains.models import Address
from chains.models import AddressUsage
from chains.models import ChainType
from chains.models import VaultSlot
from chains.models import VaultSlotUsage
from chains.models import Wallet
from currencies.models import Crypto
from currencies.models import CryptoOnChain
from evm.scanner.watchers import ADDRESS_LOOKUP_CHUNK_SIZE
from evm.scanner.watchers import load_owned_addresses_for_candidates
from evm.scanner.watchers import load_token_registry
from evm.tests._fixtures import make_evm_chain
from evm.vault_slots import predict_address
from invoices.models import DifferRecipientAddress
from projects.models import Customer
from projects.models import Project


class EvmTokenRegistryTests(TestCase):
    def setUp(self):
        self.chain = make_evm_chain(
            code=ChainCode.Ethereum,
            rpc="http://watcher.local",
        )
        self.token = Crypto.objects.create(
            name="Watcher Token",
            symbol="WTKN",
            coingecko_id="watcher-token",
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
        self.address = Address.objects.create(
            wallet=self.wallet,
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=0,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000bb"
            ),
        )
        self.project = self._create_project()
        self.customer = Customer.objects.create(
            project=self.project,
            uid="watcher-customer",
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

    def test_load_token_registry_returns_supported_tokens(self):
        token_registry = load_token_registry(chain=self.chain)

        self.assertEqual(
            token_registry,
            {self.token_on_chain.address: self.token_on_chain},
        )

    def test_candidate_lookup_matches_vault_slots(self):
        unknown_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000d02"
        )

        owned_addresses = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses={self.vault_slot.address, unknown_address},
        )

        self.assertEqual(
            owned_addresses,
            frozenset({self.vault_slot.address}),
        )

    def test_candidate_lookup_matches_differ_recipient_addresses(self):
        differ_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000d04"
        )
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=differ_address,
        )

        owned_addresses = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses={differ_address},
        )

        self.assertEqual(owned_addresses, frozenset({differ_address}))

    def test_candidate_lookup_ignores_legacy_null_differ_address(self):
        # 校验收紧前写入的零地址直收行：销毁日志（to=0x0）不得被识别为入账。
        null_address = "0x0000000000000000000000000000000000000000"
        DifferRecipientAddress.objects.bulk_create(
            [
                DifferRecipientAddress(
                    project=self.project,
                    chain_type=ChainType.EVM,
                    address=null_address,
                )
            ]
        )

        owned_addresses = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses={null_address},
        )

        self.assertEqual(owned_addresses, frozenset())

    def test_candidate_lookup_excludes_non_candidate_addresses(self):
        owned_addresses = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses={self.address.address},
        )

        self.assertEqual(owned_addresses, frozenset())

    def test_candidate_lookup_scopes_vault_slots_to_chain(self):
        other_chain = make_evm_chain(
            code=ChainCode.BSC,
            rpc="http://watcher-other.local",
        )
        other_customer = Customer.objects.create(
            project=self.project,
            uid="watcher-customer-other-chain",
        )
        other_slot_address = Web3.to_checksum_address(
            "0x0000000000000000000000000000000000000d03"
        )
        VaultSlot.objects.create(
            customer=other_customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=other_chain,
            address=other_slot_address,
            salt=b"\x03" * 32,
        )

        owned_addresses = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses={self.vault_slot.address, other_slot_address},
        )

        self.assertEqual(owned_addresses, frozenset({self.vault_slot.address}))

    def test_next_round_reads_current_token_configuration(self):
        # 不经过 save 信号，下一轮也必须按当前启用状态和精度扫描。
        rows = CryptoOnChain.objects.filter(pk=self.token_on_chain.pk)
        initial = load_token_registry(chain=self.chain)
        rows.update(active=False)
        self.assertNotIn(
            self.token_on_chain.address, load_token_registry(chain=self.chain)
        )
        rows.update(active=True, decimals=6)
        current = load_token_registry(chain=self.chain)
        self.assertEqual(initial[self.token_on_chain.address].decimals, 18)
        self.assertEqual(current[self.token_on_chain.address].decimals, 6)
        Crypto.objects.filter(pk=self.token.pk).update(active=False)
        self.assertNotIn(
            self.token_on_chain.address, load_token_registry(chain=self.chain)
        )

    def test_candidate_lookup_matches_owned_addresses_across_chunks(self):
        # 候选集跨多个分片时，各来源（VaultSlot / DifferRecipientAddress）的命中结果
        # 必须完整合并，不能只剩某一片的结果。
        vault_slot_addresses = set()
        for index in range(3):
            customer = Customer.objects.create(
                project=self.project,
                uid=f"watcher-chunk-customer-{index}",
            )
            address = Web3.to_checksum_address(f"0x{0x3000 + index:040x}")
            VaultSlot.objects.create(
                customer=customer,
                usage=VaultSlotUsage.DEPOSIT,
                chain=self.chain,
                address=address,
                salt=bytes([index + 1]) * 32,
            )
            vault_slot_addresses.add(address)

        differ_addresses = set()
        for index in range(2):
            address = Web3.to_checksum_address(f"0x{0x3100 + index:040x}")
            DifferRecipientAddress.objects.create(
                project=self.project,
                chain_type=ChainType.EVM,
                address=address,
            )
            differ_addresses.add(address)

        unknown_addresses = {
            Web3.to_checksum_address(f"0x{0x3200 + index:040x}") for index in range(4)
        }
        candidates = vault_slot_addresses | differ_addresses | unknown_addresses

        unchunked = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses=candidates,
        )
        # 分片尺寸压到 2，强制切成多片，结果必须与一次性查询完全一致。
        with patch("evm.scanner.watchers.ADDRESS_LOOKUP_CHUNK_SIZE", 2):
            chunked = load_owned_addresses_for_candidates(
                chain=self.chain,
                addresses=candidates,
            )

        expected = frozenset(vault_slot_addresses | differ_addresses)
        self.assertEqual(unchunked, expected)
        self.assertEqual(chunked, expected)

    def test_candidate_lookup_handles_candidate_set_larger_than_chunk_size(self):
        # 单个日志窗口可抽出上万个候选地址，超过分片尺寸时必须照常返回正确结果，
        # 而不是把超大 address__in 直接下发给 DB。
        candidates = {
            Web3.to_checksum_address(f"0x{0x4000 + index:040x}")
            for index in range(ADDRESS_LOOKUP_CHUNK_SIZE * 2 + 1)
        }
        candidates.add(self.vault_slot.address)

        owned_addresses = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses=candidates,
        )

        self.assertEqual(owned_addresses, frozenset({self.vault_slot.address}))

    def _create_project(self) -> Project:
        suffix = Project.objects.count()
        return Project.objects.create(
            name=f"watcher-project-{suffix}",
            webhook="https://example.com/webhook",
        )


class CrossChainDepositSlotTests(TestCase):
    """充值地址跨 EVM 链共用时，扫描应能识别并按需补建本链 VaultSlot。"""

    def setUp(self):
        self.eth = make_evm_chain(code=ChainCode.Ethereum, rpc="http://eth.local")
        self.bsc = make_evm_chain(code=ChainCode.BSC, rpc="http://bsc.local")
        self.vault_address = Web3.to_checksum_address("0x" + "11" * 20)
        self.project = Project.objects.create(
            name="xchain-project",
            webhook="https://example.com/webhook",
            evm_vault=self.vault_address,
        )
        self.customer = Customer.objects.create(
            project=self.project,
            uid="xchain-customer",
        )
        self.salt = VaultSlot.build_salt(
            usage=VaultSlotUsage.DEPOSIT,
            customer=self.customer,
        )
        # 充值地址跨 EVM 链确定相同：用任一 EVM 链预测即可。
        self.deposit_address = predict_address(
            chain=self.eth,
            vault=self.vault_address,
            salt=self.salt,
        )
        # 客户只在 Ethereum 取过充值地址：仅有 ETH 行、无 BSC 行。
        self.eth_slot = VaultSlot.objects.create(
            customer=self.customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.eth,
            address=self.deposit_address,
            salt=self.salt,
        )

    def test_cross_chain_deposit_is_recognized_and_slot_materialized(self):
        owned = load_owned_addresses_for_candidates(
            chain=self.bsc,
            addresses={self.deposit_address},
        )

        self.assertEqual(owned, frozenset({self.deposit_address}))
        slot = VaultSlot.objects.get(
            chain=self.bsc,
            customer=self.customer,
            usage=VaultSlotUsage.DEPOSIT,
        )
        self.assertEqual(slot.address, self.deposit_address)
        self.assertEqual(bytes(slot.salt), self.salt)
        # ERC20 充值不预部署：补建只落行，部署留给归集前置闸门按需触发。
        self.assertFalse(slot.is_deployed)

    def test_materialized_slot_does_not_report_vault_slot_fee_again(self):
        from common.tests.job_helpers import queued_args

        def open_callbacks():
            return [
                args["payload"]
                for args in queued_args("common.deliver_saas_callback")
                if args["payload"]["event"] == "vault_slot.created"
            ]

        # setUp 建 ETH 行时已报过一次充值用户开通费
        self.assertEqual(len(open_callbacks()), 1)

        load_owned_addresses_for_candidates(
            chain=self.bsc,
            addresses={self.deposit_address},
        )

        # 跨链补建的 BSC 行与 ETH 行同地址，不再上报
        self.assertTrue(
            VaultSlot.objects.filter(chain=self.bsc, customer=self.customer).exists()
        )
        self.assertEqual(len(open_callbacks()), 1)

    def test_materialize_is_idempotent_across_repeated_windows(self):
        load_owned_addresses_for_candidates(
            chain=self.bsc,
            addresses={self.deposit_address},
        )
        owned = load_owned_addresses_for_candidates(
            chain=self.bsc,
            addresses={self.deposit_address},
        )

        self.assertEqual(owned, frozenset({self.deposit_address}))
        self.assertEqual(
            VaultSlot.objects.filter(
                chain=self.bsc,
                customer=self.customer,
                usage=VaultSlotUsage.DEPOSIT,
            ).count(),
            1,
        )

    def test_mainnet_deposit_is_not_materialized_on_testnet(self):
        # 主网/测试网隔离：生产项目（is_test=False）的充值地址不得被补建到测试网，
        # 否则测试币会进入生产 Deposit/回调记账。
        sepolia = make_evm_chain(code=ChainCode.Sepolia, rpc="http://sepolia.local")

        owned = load_owned_addresses_for_candidates(
            chain=sepolia,
            addresses={self.deposit_address},
        )

        self.assertEqual(owned, frozenset())
        self.assertFalse(VaultSlot.objects.filter(chain=sepolia).exists())

    def test_existing_target_slot_with_different_address_not_owned(self):
        # 该客户在本链已有「地址不同」的历史槽位（基础合约地址曾轮换）：候选地址在本链并无
        # 对应 VaultSlot，不能标记 owned，否则 scanner 造出无法匹配 Deposit 的 Unmatched。
        rotated_address = Web3.to_checksum_address("0x" + "33" * 20)
        VaultSlot.objects.create(
            customer=self.customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.bsc,
            address=rotated_address,
            salt=b"\x07" * 32,
        )

        owned = load_owned_addresses_for_candidates(
            chain=self.bsc,
            addresses={self.deposit_address},
        )

        self.assertEqual(owned, frozenset())
        slot = VaultSlot.objects.get(chain=self.bsc, customer=self.customer)
        self.assertEqual(slot.address, rotated_address)

    def test_recompute_mismatch_is_rejected(self):
        # 源行地址与 (vault, salt) 不自洽：本链复算结果不等于该地址，拒绝补建，
        # 避免把无法在本链部署归集的地址记成充值。
        bogus_customer = Customer.objects.create(
            project=self.project,
            uid="xchain-bogus",
        )
        bogus_address = Web3.to_checksum_address("0x" + "22" * 20)
        VaultSlot.objects.create(
            customer=bogus_customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.eth,
            address=bogus_address,
            salt=b"\x09" * 32,
        )

        owned = load_owned_addresses_for_candidates(
            chain=self.bsc,
            addresses={bogus_address},
        )

        self.assertEqual(owned, frozenset())
        self.assertFalse(
            VaultSlot.objects.filter(
                chain=self.bsc,
                customer=bogus_customer,
            ).exists()
        )

    def test_invoice_slot_is_not_materialized_cross_chain(self):
        # 账单槽位跨链不自动补建：付错链与充值语义不同。
        invoice_salt = VaultSlot.build_salt(
            usage=VaultSlotUsage.INVOICE,
            project_id=self.project.pk,
            invoice_index=7,
        )
        invoice_address = predict_address(
            chain=self.eth,
            vault=self.vault_address,
            salt=invoice_salt,
        )
        VaultSlot.objects.create(
            usage=VaultSlotUsage.INVOICE,
            chain=self.eth,
            project=self.project,
            invoice_index=7,
            address=invoice_address,
            salt=invoice_salt,
        )

        owned = load_owned_addresses_for_candidates(
            chain=self.bsc,
            addresses={invoice_address},
        )

        self.assertEqual(owned, frozenset())
        self.assertFalse(
            VaultSlot.objects.filter(
                chain=self.bsc,
                usage=VaultSlotUsage.INVOICE,
            ).exists()
        )
