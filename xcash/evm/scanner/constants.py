from __future__ import annotations

from web3 import Web3

# ERC20 Transfer 事件签名主题，所有日志扫描都依赖这一稳定标识。
ERC20_TRANSFER_TOPIC0 = Web3.to_hex(
    Web3.keccak(text="Transfer(address,address,uint256)")
)

# VaultSlot 原生币接收事件签名主题；log.address 即 VaultSlot 地址。
XCASH_NATIVE_RECEIVED_TOPIC0 = Web3.to_hex(
    Web3.keccak(text="XcashNativeReceived(address,uint256)")
)
