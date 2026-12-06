from collections.abc import Callable

from rest_framework.throttling import AnonRateThrottle
from rest_framework.throttling import SimpleRateThrottle

from common.utils.security import client_ip


def client_ip_ratelimit_key(scope: str) -> Callable[..., str]:
    """生成 django-smart-ratelimit 的 IP 维度限流 key 函数，取值与 IP 白名单同源。

    不能用库自带的 key="ip"：它在对端属于受信代理时取 X-Forwarded-For 最右侧的
    非受信项。宿主 Nginx 按 README 模板只覆写 X-Real-IP、透传客户端的 XFF，容器
    Caddy 对受信对端又只追加不覆写，于是客户端伪造的 XFF 会原样成为限流身份，
    每换一个值就换一个桶。client_ip 只采信受信代理覆写的 X-Real-IP，不可伪造。

    scope 必须按端点区分：该库直接以 key 作为 Redis 键，不拼视图名，也不拼窗口。
    不同端点共用一个键时，滑动窗口脚本每次都按调用方自己的窗口清理旧记录——
    易支付下单（60 秒窗口）的一次请求就会清掉后台登录（1 小时窗口）攒下的失败
    记录，登录防爆破随之失效；同一出口的正常易支付流量也会挤占后台登录额度。
    """

    def ratelimit_key(request, *_args, **_kwargs) -> str:
        return f"{scope}:ip:{client_ip(request) or 'unknown'}"

    return ratelimit_key


class TrustedProxyIdentThrottle(SimpleRateThrottle):
    """限流身份取自受信代理判定后的真实客户端 IP。

    DRF 默认的 get_ident 在未配置 NUM_PROXIES 时，会把整条 X-Forwarded-For
    直接当作限流身份——该头完全由调用方控制，换个值就换一个限流桶，限流形同虚设。
    这里改用与 IP 白名单同源的 client_ip：只有受信代理转发的 X-Real-IP 被采信。
    """

    def get_ident(self, request):
        return client_ip(request) or "unknown"


class TrustedProxyAnonRateThrottle(TrustedProxyIdentThrottle, AnonRateThrottle):
    """全局匿名限流，身份同样取自受信代理判定后的真实 IP。

    MRO 让 get_ident 取自 TrustedProxyIdentThrottle，其余行为与 AnonRateThrottle 一致。
    """


class InvoicePublicIPThrottle(TrustedProxyIdentThrottle):
    """Invoice 公开端点的纯 IP 总量限流，与按单号分桶的限流叠加使用。

    单号级限流的桶以 sys_no + IP 为 key，攻击者每次换一个 sys_no 就是一个新桶，
    可无上限地打 Invoice 查询并在 Redis 里制造限流键。这里只按 IP 计数，封住总量。

    不复用全局匿名限流（anon）：支付页每 1.5s 轮询一次详情，单个买家约 40 次/分钟，
    同一 CGNAT 出口后的多名买家会共用一个 IP，额度必须明显宽于 anon。
    """

    scope = "invoice_public_ip"

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class BaseInvoiceThrottle(TrustedProxyIdentThrottle):
    """Invoice 公开端点的公共限流基类，按 sys_no + IP 双维度限流。"""

    def get_cache_key(self, request, view):
        # 以 sys_no（路径参数）+ 客户端 IP 作为限流维度
        sys_no = view.kwargs.get("sys_no", "unknown")
        ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": f"{sys_no}:{ident}"}


class InvoiceRetrieveThrottle(BaseInvoiceThrottle):
    """公开账单详情接口的频率限制。

    前端通常会对详情页轮询支付状态，因此需要独立于 select_method 限流。
    """

    scope = "invoice_retrieve"


class AppidThrottle(TrustedProxyIdentThrottle):
    """按 appid 维度限流，用于商户 API 高风险操作。"""

    def get_cache_key(self, request, view):
        from common.consts import APPID_HEADER

        appid = request.headers.get(APPID_HEADER, "unknown")
        ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": f"{appid}:{ident}"}


class VaultSlotThrottle(AppidThrottle):
    """VaultSlot 地址获取接口的频率限制，防止批量占用槽位。"""

    scope = "vault_slot"


class InvoiceSelectMethodThrottle(BaseInvoiceThrottle):
    """公开切换支付方式接口的频率限制。

    防止攻击者无凭证枚举账单或滥用 select_method 占用支付组合。
    """

    scope = "invoice_select_method"
