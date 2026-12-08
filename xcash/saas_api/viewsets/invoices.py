from datetime import timedelta

import shortuuid
from django.db import IntegrityError
from django.db import transaction as db_transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status as drf_status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet
from saas_api.authentication import SaasTokenAuthentication
from saas_api.csv_export import csv_response
from saas_api.csv_export import escape_formula
from saas_api.csv_export import iso
from saas_api.invoice_status import DISPLAY_STATUS_FILTERS
from saas_api.invoice_status import display_status
from saas_api.list_filters import filter_invoices
from saas_api.serializers.invoices import SaasInvoiceCreateSerializer
from saas_api.serializers.invoices import SaasInvoiceDetailSerializer

from common.error_codes import ErrorCode
from common.exceptions import APIError
from common.permission_check import check_saas_permission
from common.permissions import RejectAll
from common.utils.math import format_decimal_stripped
from invoices.models import Invoice
from invoices.service import InvoiceService
from projects.models import Project

EXPORT_COLUMNS = [
    "sys_no",
    "out_no",
    "title",
    "status",
    "currency",
    "amount",
    "crypto",
    "chain",
    "pay_amount",
    "pay_address",
    "worth",
    "tx_hash",
    "from_address",
    "risk_level",
    "created_at",
    "expires_at",
]


def export_row(invoice: Invoice) -> list:
    transfer = invoice.transfer
    assessment = getattr(transfer, "aml_assessment", None) if transfer else None
    return [
        invoice.sys_no,
        escape_formula(invoice.out_no),
        escape_formula(invoice.title),
        display_status(invoice),
        invoice.currency_id,
        format_decimal_stripped(invoice.amount),
        invoice.crypto.symbol if invoice.crypto else "",
        invoice.chain.code if invoice.chain else "",
        format_decimal_stripped(invoice.pay_amount),
        escape_formula(invoice.pay_address),
        format_decimal_stripped(invoice.worth),
        escape_formula(transfer.hash if transfer else ""),
        escape_formula(transfer.from_address if transfer else ""),
        assessment.risk_level if assessment else "",
        iso(invoice.created_at),
        iso(invoice.expires_at),
    ]


class SaasInvoiceViewSet(ModelViewSet):
    """内部 Invoice API：供 SaaS 商户中心查询、导出与一键创建收款账单。"""

    authentication_classes = [SaasTokenAuthentication]
    permission_classes = [IsAuthenticated]
    lookup_field = "sys_no"
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        queryset = Invoice.objects.filter(
            project__appid=self.kwargs["project_appid"]
        ).select_related(
            "crypto",
            "chain",
            # TransferSerializer 读 tx.chain / tx.crypto，confirm_progress 也要读
            # transfer.chain；不预加载时列表每行各多两次查询。
            "transfer__chain",
            "transfer__crypto",
            "transfer__aml_assessment",
        )
        if self.action in ("list", "export"):
            # 状态、关键字、公链/币种、创建时间区间可任意组合；导出与列表同一口径
            queryset = self.filter_by_display_status(queryset)
            queryset = filter_invoices(queryset, self.request.query_params)
        return queryset

    def filter_by_display_status(self, queryset):
        """按商户可见状态筛选，口径与 stats/invoice-status-counts 一致。"""
        status = self.request.query_params.get("status")
        if not status:
            return queryset
        condition = DISPLAY_STATUS_FILTERS.get(status)
        if condition is None:
            raise APIError(
                ErrorCode.PARAMETER_ERROR,
                f"status 只能是 {' / '.join(DISPLAY_STATUS_FILTERS)}",
            )
        return queryset.filter(condition)

    def create(self, request, project_appid=None):
        """商户中心一键创建收款账单 / 测试账单，无需编写签名代码即可获得收银台链接。"""
        project = get_object_or_404(Project, appid=project_appid)
        if not project.active:
            raise APIError(ErrorCode.ACCESS_DENY)
        ready, errors = project.is_ready
        if not ready:
            raise APIError(
                ErrorCode.PROJECT_NOT_READY,
                detail="; ".join(str(e) for e in errors),
            )
        check_saas_permission(appid=project.appid, action="invoice")

        serializer = SaasInvoiceCreateSerializer(data=request.data)
        if not serializer.is_valid():
            raise APIError(ErrorCode.PARAMETER_ERROR, detail=serializer.errors)
        validated = serializer.validated_data

        out_no = (validated.get("out_no") or "").strip() or (
            f"DASH-{shortuuid.ShortUUID().random(length=10).upper()}"
        )
        title = (validated.get("title") or "").strip() or "收款账单"

        InvoiceService.ensure_waiting_capacity(project)
        methods = InvoiceService.finalize_methods(
            project=project,
            requested=validated.get("methods") or {},
        )

        try:
            with db_transaction.atomic():
                invoice = Invoice.objects.create(
                    project=project,
                    out_no=out_no,
                    title=title,
                    currency_id=validated["currency"],
                    amount=validated["amount"],
                    methods=methods,
                    expires_at=timezone.now()
                    + timedelta(minutes=validated["duration"]),
                    notify_url=validated.get("notify_url") or "",
                    return_url=validated.get("return_url") or "",
                )
        except IntegrityError as exc:
            raise APIError(ErrorCode.DUPLICATE_OUT_NO) from exc

        InvoiceService.initialize_invoice(invoice)
        return Response(
            SaasInvoiceDetailSerializer(invoice, context={"request": request}).data,
            status=drf_status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=["get"])
    def export(self, request, project_appid=None):
        """按与列表相同的筛选条件导出 CSV，不分页，超过行数上限返回 400。"""
        queryset = self.get_queryset().order_by("-created_at", "-pk")
        return csv_response(
            queryset,
            columns=EXPORT_COLUMNS,
            to_row=export_row,
            filename_prefix="invoices",
        )

    def get_serializer_class(self):
        if self.action == "create":
            return SaasInvoiceCreateSerializer
        return SaasInvoiceDetailSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve", "create", "export"):
            return [IsAuthenticated()]
        return [RejectAll()]
