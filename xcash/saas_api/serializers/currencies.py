from rest_framework import serializers

from chains.models import Chain
from currencies.models import Crypto
from currencies.models import CryptoOnChain


class CryptoOnChainSerializer(serializers.ModelSerializer):
    chain = serializers.SlugRelatedField(slug_field="code", read_only=True)

    class Meta:
        model = CryptoOnChain
        fields = ["chain", "address", "decimals"]


class SaasCryptoSerializer(serializers.ModelSerializer):
    crypto_on_chains = CryptoOnChainSerializer(many=True, read_only=True)
    # icon 是 Crypto 派生的只读 property，ModelSerializer 不会自动识别，显式声明。
    icon = serializers.CharField(read_only=True)

    class Meta:
        model = Crypto
        fields = [
            "name",
            "symbol",
            "icon",
            "is_native",
            "prices",
            "active",
            "crypto_on_chains",
        ]


class SaasChainSerializer(serializers.ModelSerializer):
    native_coin = serializers.SerializerMethodField()
    # name/icon 是 code 派生的只读 property，ModelSerializer 不会自动识别，显式声明。
    name = serializers.CharField(read_only=True)
    icon = serializers.CharField(read_only=True)

    class Meta:
        model = Chain
        fields = [
            "code",
            "name",
            "icon",
            "type",
            "native_coin",
            "confirm_block_count",
            "active",
            # 关闭时平台不代付本链合约部署 / 归集，SaaS 据此提示商户自行归集
            "auto_collect_enabled",
        ]

    def get_native_coin(self, obj) -> str:
        return obj.spec.native_coin_symbol
