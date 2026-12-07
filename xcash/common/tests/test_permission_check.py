from __future__ import annotations

import time
from unittest.mock import Mock
from unittest.mock import patch

import httpx
from django.core.cache import cache
from django.db import transaction
from django.test import TestCase
from django.test import override_settings

from common.error_codes import ErrorCode
from common.exceptions import APIError
from common.permission_check import check_saas_permission
from common.permission_check import fetch_saas_permission_now
from common.permission_check import get_saas_aml_supported
from common.permission_check import get_saas_auto_collect_enabled
from common.permission_check import get_saas_deposit_customer_limit
from common.permission_check import get_saas_invoice_vault_slot_limit
from common.permission_check import get_saas_predeploy_enabled
from common.permission_check import refresh_saas_permission


@override_settings(
    IS_SAAS=True,
    SAAS_API_TOKEN="xcash-saas-token",
    SAAS_CALLBACK_URL="http://saas",
)
class CheckSaasPermissionTest(TestCase):
    """check_saas_permission 主入口的行为测试。

    新策略：完全基于本地缓存判定；缺缓存或 stale 缓存只派发后台刷新，不阻塞主链路。
    """

    def setUp(self):
        cache.clear()

    @patch("common.permission_check.refresh_executor")
    def test_cold_start_passes_through_and_schedules_refresh(self, mock_executor):
        """无缓存 → 默认放行 + 派发刷新任务。"""

        check_saas_permission(appid="XC-new", action="deposit")  # 不抛
        mock_executor.return_value.submit.assert_called_once_with(
            refresh_saas_permission, appid="XC-new"
        )

    @patch("common.permission_check.refresh_executor")
    def test_fresh_cache_no_refresh(self, mock_executor):
        """命中新缓存（fetched_at < 60s）→ 不派发刷新。"""

        cache.set(
            "saas:permission:XC-a",
            {"frozen": False, "_fetched_at": time.time()},
            None,
        )

        check_saas_permission(appid="XC-a", action="deposit")
        mock_executor.return_value.submit.assert_not_called()

    @patch("common.permission_check.refresh_executor")
    def test_stale_cache_triggers_refresh_but_uses_cache(self, mock_executor):
        """命中 stale 缓存（fetched_at > 60s）→ 派发刷新，本次仍按旧缓存判定。"""

        cache.set(
            "saas:permission:XC-a",
            {"frozen": False, "_fetched_at": time.time() - 120},
            None,
        )

        check_saas_permission(appid="XC-a", action="deposit")  # 旧缓存说放行
        mock_executor.return_value.submit.assert_called_once_with(
            refresh_saas_permission, appid="XC-a"
        )

    @patch("common.permission_check.refresh_executor")
    def test_refresh_lock_dedupes_within_window(self, mock_executor):
        """同一 appid 在锁窗口内多次触发，只派发一次刷新任务。"""

        # 3 次 cold start，预期只派发 1 次
        check_saas_permission(appid="XC-dup", action="deposit")
        check_saas_permission(appid="XC-dup", action="deposit")
        check_saas_permission(appid="XC-dup", action="deposit")

        self.assertEqual(mock_executor.return_value.submit.call_count, 1)

    @patch("common.permission_check.refresh_executor")
    def test_refresh_lock_is_per_appid(self, mock_executor):
        """不同 appid 的刷新锁互不干扰。"""

        check_saas_permission(appid="XC-a", action="deposit")
        check_saas_permission(appid="XC-b", action="deposit")

        self.assertEqual(mock_executor.return_value.submit.call_count, 2)

    def test_frozen_user_denied(self):
        """缓存里 frozen=True → 拒绝。"""

        cache.set(
            "saas:permission:XC-frozen",
            {"frozen": True, "_fetched_at": time.time()},
            None,
        )

        with self.assertRaises(APIError) as ctx:
            check_saas_permission(appid="XC-frozen", action="deposit")
        self.assertEqual(ctx.exception.error_code, ErrorCode.ACCOUNT_FROZEN)

    @patch("common.permission_check.refresh_executor")
    def test_frozen_rejection_still_refreshes_after_request_rollback(
        self, mock_executor
    ):
        """冻结态被拒的请求事务会回滚，刷新不能跟着回滚：否则 SaaS 侧解冻后仍被拒到缓存过期。"""

        cache.set(
            "saas:permission:XC-thaw",
            {"frozen": True, "_fetched_at": time.time() - 120},
            None,
        )

        with self.assertRaises(APIError), transaction.atomic():
            check_saas_permission(appid="XC-thaw", action="deposit")

        mock_executor.return_value.submit.assert_called_once_with(
            refresh_saas_permission, appid="XC-thaw"
        )

    def test_deposit_action_does_not_require_legacy_feature_flag(self):
        """旧充值权限字段已移除；缓存缺该字段时 deposit 也只看 frozen。"""

        cache.set(
            "saas:permission:XC-d",
            {
                "frozen": False,
                "_fetched_at": time.time(),
            },
            None,
        )

        check_saas_permission(appid="XC-d", action="deposit")

    def test_invoice_action_ignores_legacy_permission_fields(self):
        """账号状态入口只看 frozen；历史链币白名单字段不再参与判定。"""

        cache.set(
            "saas:permission:XC-invoice",
            {
                "frozen": False,
                "allowed_chain_codes": ["ethereum-mainnet"],
                "allowed_crypto_symbols": ["USDT"],
                "_fetched_at": time.time(),
            },
            None,
        )

        check_saas_permission(appid="XC-invoice", action="invoice")

    def test_deposit_action_keeps_account_status_separate_from_whitelist_fields(self):
        """Deposit 默认开放所有链和币种，历史白名单字段不再参与判定。"""

        cache.set(
            "saas:permission:XC-deposit-all-methods",
            {
                "frozen": False,
                "allowed_chain_codes": ["ethereum-mainnet"],
                "allowed_crypto_symbols": ["USDT"],
                "_fetched_at": time.time(),
            },
            None,
        )

        check_saas_permission(appid="XC-deposit-all-methods", action="deposit")

    def test_deposit_customer_limit_preserves_zero(self):
        cache.set(
            "saas:permission:XC-zero-deposit-customer-limit",
            {
                "frozen": False,
                "max_deposit_customers": 0,
                "_fetched_at": time.time(),
            },
            None,
        )

        self.assertEqual(
            get_saas_deposit_customer_limit(
                appid="XC-zero-deposit-customer-limit",
            ),
            0,
        )

    def test_invoice_vault_slot_limit_reads_positive_integer(self):
        cache.set(
            "saas:permission:XC-invoice-slot-limit",
            {
                "frozen": False,
                "max_invoice_vault_slots_per_chain": "12",
                "_fetched_at": time.time(),
            },
            None,
        )

        self.assertEqual(
            get_saas_invoice_vault_slot_limit(appid="XC-invoice-slot-limit"),
            12,
        )

    @patch("common.permission_check.refresh_executor")
    def test_aml_supported_reads_cache_and_defaults_to_true(self, mock_executor):
        cases = (
            ({"aml_supported": False}, False),
            ({"aml_supported": True}, True),
            # 老缓存缺 key（SaaS 升级前写入）按支持处理，不静默关掉已开启的筛查
            ({}, True),
        )
        for index, (payload, expected) in enumerate(cases):
            appid = f"XC-aml-supported-{index}"
            cache.set(
                f"saas:permission:{appid}",
                {"frozen": False, "_fetched_at": time.time(), **payload},
                None,
            )
            self.assertIs(get_saas_aml_supported(appid=appid), expected)

        # 冷缓存也按支持处理
        self.assertIs(get_saas_aml_supported(appid="XC-aml-cold"), True)

    @patch("common.permission_check.refresh_executor")
    def test_auto_collect_reads_cache_and_defaults_to_enabled(self, mock_executor):
        cases = (
            ({"auto_collect": False}, False),
            ({"auto_collect": True}, True),
            # 老缓存缺 key（SaaS 升级前写入）按开启处理，不让全平台归集停摆
            ({}, True),
        )
        for index, (payload, expected) in enumerate(cases):
            appid = f"XC-auto-collect-{index}"
            cache.set(
                f"saas:permission:{appid}",
                {"frozen": False, "_fetched_at": time.time(), **payload},
                None,
            )
            self.assertIs(get_saas_auto_collect_enabled(appid=appid), expected)

        # 冷缓存也按开启处理
        self.assertIs(get_saas_auto_collect_enabled(appid="XC-auto-collect-cold"), True)

    @patch("common.permission_check.refresh_executor")
    def test_predeploy_reads_cache_and_defaults_to_enabled_for_missing_key(
        self, mock_executor
    ):
        cases = (
            ({"predeploy": False}, False),
            ({"predeploy": True}, True),
            # 老版本 SaaS 未下发该 key 时放行，避免先升级引擎时原生币收款停摆
            ({}, True),
        )
        for index, (payload, expected) in enumerate(cases):
            appid = f"XC-predeploy-{index}"
            cache.set(
                f"saas:permission:{appid}",
                {"frozen": False, "_fetched_at": time.time(), **payload},
                None,
            )
            self.assertIs(get_saas_predeploy_enabled(appid=appid), expected)

    @patch("common.permission_check.refresh_executor")
    def test_predeploy_cold_cache_fetches_synchronously(self, mock_executor):
        # 冷缓存同步拉取 SaaS：已付费商户缓存过期后的首个请求不被误拒。
        # conftest 默认桩掉了同步拉取，这里换回真实实现，只桩 HTTP 这一层。
        with (
            patch(
                "common.permission_check.fetch_saas_permission_now",
                fetch_saas_permission_now,
            ),
            patch(
                "common.permission_check._fetch_from_saas",
                return_value={"frozen": False, "predeploy": True},
            ) as fetch,
        ):
            self.assertIs(get_saas_predeploy_enabled(appid="XC-predeploy-cold"), True)
        fetch.assert_called_once_with("XC-predeploy-cold")
        # 拉到的权限写入缓存，后续请求直接命中
        self.assertIsNotNone(cache.get("saas:permission:XC-predeploy-cold"))

    @patch("common.permission_check.refresh_executor")
    def test_predeploy_cold_cache_denies_when_saas_unreachable(self, mock_executor):
        # 与其他开关的 fail-open 不同：拉不到就按未开通，新注册空账号的首个请求必然冷缓存
        with (
            patch(
                "common.permission_check.fetch_saas_permission_now",
                fetch_saas_permission_now,
            ),
            patch(
                "common.permission_check._fetch_from_saas",
                side_effect=httpx.ConnectError("down"),
            ),
        ):
            self.assertIs(get_saas_predeploy_enabled(appid="XC-predeploy-down"), False)

    @patch("common.permission_check.refresh_executor")
    def test_predeploy_granted_survives_saas_outage_after_cache_expiry(
        self, mock_executor
    ):
        # 曾明确开通的商户：SaaS 长时间不可达、权限缓存已过期，仍照常放行且不阻塞同步拉取
        with patch(
            "common.permission_check._fetch_from_saas",
            return_value={"frozen": False, "predeploy": True},
        ):
            refresh_saas_permission(appid="XC-granted")
        cache.delete("saas:permission:XC-granted")

        with patch("common.permission_check.fetch_saas_permission_now") as fetch:
            self.assertIs(get_saas_predeploy_enabled(appid="XC-granted"), True)
        fetch.assert_not_called()

    @patch("common.permission_check.refresh_executor")
    def test_predeploy_granted_revoked_by_explicit_false(self, mock_executor):
        # SaaS 明确下发 predeploy=False（如门槛上调）时撤销长期记录，冷缓存回到拉不到即拒绝
        for predeploy in (True, False):
            with patch(
                "common.permission_check._fetch_from_saas",
                return_value={"frozen": False, "predeploy": predeploy},
            ):
                refresh_saas_permission(appid="XC-revoked")
        cache.delete("saas:permission:XC-revoked")

        self.assertIs(get_saas_predeploy_enabled(appid="XC-revoked"), False)

    @override_settings(IS_SAAS=False)
    def test_predeploy_self_hosted_always_enabled(self):
        cache.set(
            "saas:permission:XC-self",
            {"frozen": False, "predeploy": False, "_fetched_at": time.time()},
            None,
        )
        self.assertIs(get_saas_predeploy_enabled(appid="XC-self"), True)

    def test_invoice_vault_slot_limit_missing_or_invalid_means_fallback(self):
        cases = (
            {},
            {"max_invoice_vault_slots_per_chain": None},
            {"max_invoice_vault_slots_per_chain": 0},
            {"max_invoice_vault_slots_per_chain": "bad"},
        )

        for index, payload in enumerate(cases):
            appid = f"XC-invoice-slot-fallback-{index}"
            cached_payload = {
                "frozen": False,
                "_fetched_at": time.time(),
                **payload,
            }
            cache.set(f"saas:permission:{appid}", cached_payload, None)

            self.assertIsNone(get_saas_invoice_vault_slot_limit(appid=appid))

    @override_settings(IS_SAAS=False)
    @patch("common.permission_check.refresh_executor")
    def test_self_hosted_pass_through_no_refresh(self, mock_executor):
        """IS_SAAS=False（自托管）：直接放行，且不派发任务。"""

        check_saas_permission(appid="XC-a", action="deposit")
        mock_executor.return_value.submit.assert_not_called()

    def test_missing_appid_raises_invalid_appid(self):
        """appid=None 直接抛 INVALID_APPID。"""

        with self.assertRaises(APIError) as ctx:
            check_saas_permission(appid=None, action="deposit")
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_APPID)

    def test_empty_appid_raises_invalid_appid(self):
        """appid='' 也走 INVALID_APPID。"""

        with self.assertRaises(APIError) as ctx:
            check_saas_permission(appid="", action="deposit")
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_APPID)


@override_settings(
    IS_SAAS=True,
    SAAS_API_TOKEN="xcash-saas-token",
    SAAS_CALLBACK_URL="http://saas",
)
class RefreshSaasPermissionTaskTest(TestCase):
    """refresh_saas_permission 后台刷新本体的行为测试。"""

    def setUp(self):
        cache.clear()

    @patch("common.permission_check.http_client")
    def test_task_writes_cache_with_fetched_at(self, mock_http):
        """任务成功 → 缓存被覆写，含 _fetched_at 时间戳。"""

        mock_resp = Mock()
        mock_resp.json.return_value = {
            "appid": "XC-r",
            "frozen": False,
        }
        mock_resp.raise_for_status.return_value = None
        mock_http.post.return_value = mock_resp

        before = time.time()
        refresh_saas_permission(appid="XC-r")
        after = time.time()

        cached = cache.get("saas:permission:XC-r")
        self.assertIsNotNone(cached)
        self.assertIn("_fetched_at", cached)
        self.assertGreaterEqual(cached["_fetched_at"], before)
        self.assertLessEqual(cached["_fetched_at"], after)

    @patch("common.permission_check.http_client")
    def test_task_failure_keeps_old_cache(self, mock_http):
        """任务调 SaaS 失败 → 旧缓存原封不动，方便后续主调用继续兜底。"""

        old = {"frozen": False, "_fetched_at": time.time() - 100}
        cache.set("saas:permission:XC-keep", old, None)

        mock_http.post.side_effect = httpx.ConnectError("boom")
        refresh_saas_permission(appid="XC-keep")

        self.assertEqual(cache.get("saas:permission:XC-keep"), old)

    @patch("common.permission_check.http_client")
    def test_task_4xx_treated_as_failure(self, mock_http):
        """SaaS 返回 4xx（如 token 错误）→ 同样视作失败，不破坏旧缓存。"""

        old = {"frozen": False, "_fetched_at": time.time() - 100}
        cache.set("saas:permission:XC-4xx", old, None)

        mock_resp = Mock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "Forbidden",
            request=Mock(),
            response=Mock(status_code=403),
        )
        mock_http.post.return_value = mock_resp

        refresh_saas_permission(appid="XC-4xx")

        self.assertEqual(cache.get("saas:permission:XC-4xx"), old)

    @override_settings(IS_SAAS=False)
    @patch("common.permission_check.http_client")
    def test_task_skips_when_no_token(self, mock_http):
        """自托管模式下任务被错误派发也不会调 SaaS。"""

        refresh_saas_permission(appid="XC-x")

        mock_http.post.assert_not_called()
