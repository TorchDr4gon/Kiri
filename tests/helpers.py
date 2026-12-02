"""项目路径、配置样例和合成 TLS 数据；不依赖终端界面。"""

from pathlib import Path

import kiri_config as config_module

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv" / "bin" / "python"


def _u16(v: int) -> bytes:
    return v.to_bytes(2, "big")


def _u24(v: int) -> bytes:
    return v.to_bytes(3, "big")


def build_client_hello(host=None, extra_ext=False) -> bytes:
    """合成 ClientHello（单 record）。host=None 则不带 SNI 扩展。"""
    exts = b""
    if extra_ext:
        exts += _u16(0x000a) + _u16(2) + b"\x00\x02"   # 假 supported_groups
    if host is not None:
        hb = host.encode("ascii")
        sni_list = b"\x00" + _u16(len(hb)) + hb        # name_type + len + host
        ext_body = _u16(len(sni_list)) + sni_list      # list_len + 列表内容
        exts += _u16(0x0000) + _u16(len(ext_body)) + ext_body
    if extra_ext:
        exts += _u16(0x000b) + _u16(2) + b"\x01\x00"   # 假 ec_point_formats
    hs_body = (b"\x03\x03" + bytes(32)                 # version + random
               + b"\x00"                               # session_id 空
               + _u16(4) + b"\x00\x2f\xc0\x13"         # cipher_suites
               + b"\x01\x00"                           # compression
               + _u16(len(exts)) + exts)
    handshake = b"\x01" + _u24(len(hs_body)) + hs_body
    return b"\x16\x03\x01" + _u16(len(handshake)) + handshake


def make_store(folder, *, source=None, filename="config.toml"):
    path = folder / filename
    if source is not None:
        path.write_bytes(source.encode("utf-8"))
    store = config_module.ConfigStore(path)
    store.load()
    return store


def values(port=8443, host="example.com", target_port=443):
    return dict(listen_port=port, target_host=host,
                target_port=target_port, mode="raw", gap_ms=0)
