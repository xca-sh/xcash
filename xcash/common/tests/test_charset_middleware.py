"""Content-Type 带不能解码请求体的 charset（rot_13、zlib_codec 等非文本编解码器抛
LookupError，undefined、idna 抛 UnicodeError）时，公开入口（易支付下单、后台登录）
必须按 400 拒绝而不是 500。"""

import pytest
from django.urls import reverse


@pytest.mark.django_db
@pytest.mark.parametrize("url_name", ["epay-submit", "admin:login"])
@pytest.mark.parametrize(
    "media",
    [
        "application/json",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=x",
    ],
)
@pytest.mark.parametrize(
    "charset", ["rot_13", "zlib_codec", "bz2_codec", "undefined", "idna"]
)
def test_non_text_charset_rejected_with_400(client, url_name, media, charset):
    resp = client.generic(
        "POST", reverse(url_name), b"a=1", content_type=f"{media}; charset={charset}"
    )
    assert resp.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize("charset", ["utf-8", "no-such-charset"])
def test_text_and_unknown_charset_pass_through(client, charset):
    # 文本编码与查不到的 charset（Django 忽略并回退 UTF-8）不受影响，照常进入后台登录视图
    resp = client.generic(
        "POST",
        reverse("admin:login"),
        b"username=x&password=y",
        content_type=f"application/x-www-form-urlencoded; charset={charset}",
    )
    # 账号密码错误，回到登录页
    assert resp.status_code == 200
