"""The broker really starts, TLS listener included.

`start_broker` replaces a private amqtt method. An amqtt release that changed
its signature passed every other test and then crashed the container at boot.
"""
import asyncio
import socket
import ssl

from petkit_local.mqtt.broker import start_broker


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_tls_listener_accepts_the_devices_plain_rsa_cipher(tmp_path):
    tls_port = _free_port()
    broker = await start_broker(
        port=_free_port(), tls=True, tls_port=tls_port,
        certfile=str(tmp_path / "broker.crt"), keyfile=str(tmp_path / "broker.key"))
    try:
        # The device's mbedtls offers RSA key exchange only: no ECDHE, no DHE.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers("AES256-SHA:@SECLEVEL=0")
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", tls_port, ssl=ctx), 5)
        assert writer.get_extra_info("cipher")[0] == "AES256-SHA"
        writer.close()
    finally:
        await broker.shutdown()
