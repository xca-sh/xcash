from decimal import Decimal

from django.conf import settings
from django.urls import reverse
from rest_framework import serializers

from chains.serializers import TransferSerializer
from common.consts import MAX_INVOICE_DURATION
from common.consts import MIN_INVOICE_DURATION
from common.error_codes import ErrorCode
from common.exceptions import APIError
from currencies.service import FiatService
from invoices.models import CALLBACK_URL_MAX_LENGTH
from invoices.models import Invoice
from webhooks.service import delivery_url_scheme_allowed


def build_public_pay_url(obj: Invoice, request=None) -> str:
    """生成商户与买家可访问的公开收银台链接。

    SaaS 经内网主机名（如 xcash-caddy）代理请求引擎时，request.build_absolute_uri
    会得到内网地址；生产环境优先用配置的 SITE_DOMAIN（settings.DOMAIN）拼接公网 URL。
    """
    pay_path = reverse("payment-invoice", kwargs={"sys_no": obj.sys_no})
    domain = getattr(settings, "DOMAIN", "")
    scheme = getattr(settings, "SCHEME", "https")
    if domain and domain != "localhost":
        return f"{scheme}://{domain}{pay_path}"
    if request is not None:
        django_request = getattr(request, "_request", request)
        return django_request.build_absolute_uri(pay_path)
    return pay_path


class SaasInvoiceCreateSerializer(serializers.Serializer):
    """SaaS 商户中心一键创建收款账单 / 测试账单的入参校验。"""

    out_no = serializers.CharField(required=False, allow_blank=True, max_length=32)
    title = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=32,
        default="收款账单",
    )
    currency = serializers.CharField(required=False, max_length=8, default="USD")
    amount = serializers.DecimalField(
        required=True,
        max_digits=32,
        decimal_places=2,
        min_value=Decimal("0.01"),
        max_value=Decimal("1000000"),
    )
    duration = serializers.IntegerField(
        required=False,
        default=30,
        min_value=MIN_INVOICE_DURATION,
        max_value=MAX_INVOICE_DURATION,
    )
    methods = serializers.JSONField(required=False, default=dict)
    notify_url = serializers.URLField(
        required=False,
        allow_blank=True,
        max_length=CALLBACK_URL_MAX_LENGTH,
    )
    return_url = serializers.URLField(
        required=False,
        allow_blank=True,
        max_length=CALLBACK_URL_MAX_LENGTH,
    )

    def validate_currency(self, value: str) -> str:
        code = value.strip().upper()
        if not FiatService.exists(code):
            raise APIError(ErrorCode.INVALID_INVOICE_CURRENCY, detail=code)
        return code

    def validate_notify_url(self, value: str) -> str:
        if value and not delivery_url_scheme_allowed(value):
            raise serializers.ValidationError("notify_url 必须使用 https 地址")
        return value


class SaasInvoiceDetailSerializer(serializers.ModelSerializer):
    tx = TransferSerializer(source="transfer", read_only=True)
    # currency FK 的 PK 即法币 code，直接取 currency_id 输出字符串，省一次 join。
    currency = serializers.CharField(source="currency_id", read_only=True)
    crypto = serializers.SlugRelatedField(slug_field="symbol", read_only=True)
    chain = serializers.SlugRelatedField(slug_field="code", read_only=True)
    pay_url = serializers.SerializerMethodField()
    # 风险结果只存在收款转账的 AML 评估上；未绑定转账、未筛查时为 null。
    risk_level = serializers.CharField(
        source="transfer.aml_assessment.risk_level", read_only=True, allow_null=True
    )
    risk_score = serializers.DecimalField(
        source="transfer.aml_assessment.risk_score",
        max_digits=6,
        decimal_places=2,
        read_only=True,
        allow_null=True,
    )

    def get_pay_url(self, obj: Invoice) -> str:
        return build_public_pay_url(obj, self.context.get("request"))

    class Meta:
        model = Invoice
        fields = [
            "sys_no",
            "out_no",
            "title",
            "currency",
            "amount",
            "methods",
            "crypto",
            "chain",
            "pay_amount",
            "pay_address",
            "pay_url",
            "worth",
            "status",
            "protocol",
            "risk_level",
            "risk_score",
            "tx",
            "started_at",
            "expires_at",
            "notify_url",
            "return_url",
            "created_at",
            "updated_at",
        ]
