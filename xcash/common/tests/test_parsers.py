"""SafeJSONParser 行为测试：深层嵌套 JSON 返回 400 而非 500。"""

import io

import pytest
from rest_framework.exceptions import ParseError

from common.parsers import MAX_JSON_DEPTH
from common.parsers import SafeJSONParser


def test_parse_valid_json_and_brackets_inside_strings():
    payload = ('{"chain": "bsc", "note": "' + "{" * 200 + '"}').encode()
    data = SafeJSONParser().parse(io.BytesIO(payload))
    assert data == {"chain": "bsc", "note": "{" * 200}


def test_parse_at_max_depth_succeeds():
    payload = b"[" * MAX_JSON_DEPTH + b"]" * MAX_JSON_DEPTH
    result = SafeJSONParser().parse(io.BytesIO(payload))
    assert isinstance(result, list)


@pytest.mark.parametrize(
    "payload",
    [
        b"[" * (MAX_JSON_DEPTH + 1) + b"]" * (MAX_JSON_DEPTH + 1),
        b'{"a":' * (MAX_JSON_DEPTH + 1) + b"1" + b"}" * (MAX_JSON_DEPTH + 1),
        b"[" * 10000 + b"]" * 10000,
    ],
    ids=["array_over_limit", "object_over_limit", "extreme_nested_array"],
)
def test_parse_deeply_nested_json_raises_parse_error(payload):
    with pytest.raises(ParseError):
        SafeJSONParser().parse(io.BytesIO(payload))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload",
    [
        b"[" * 2000 + b"]" * 2000,
        b'{"a":' * 2000 + b"1" + b"}" * 2000,
    ],
    ids=["nested_array", "nested_object"],
)
def test_select_method_rejects_deeply_nested_json_with_400(client, payload):
    response = client.post(
        "/v1/invoice/NONEXISTENT/select-method",
        data=payload,
        content_type="application/json",
    )
    assert response.status_code == 400
