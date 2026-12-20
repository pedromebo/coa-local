"""Makes http://localhost:4566 inside coa-api reach Floci, so presigned S3 URLs work in the browser.

The functions sign S3 URLs for the endpoint their client uses. Signed for http://floci:4566
(the compose name), a URL is useless to the browser; signed for http://localhost:4566 (the
port Floci publishes on the host), it opens there. So the functions get
AWS_ENDPOINT_URL_S3=http://localhost:4566, and this forwarder sends their own S3 calls on that
address (inside the container) to Floci. Every function process and local ECS task in the
container shares it.
"""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger("coa-api.loopback")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def start(listen_port: int, target_host: str, target_port: int) -> asyncio.Server:
    async def handle(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(target_host, target_port)
        except OSError as exc:
            log.warning("cannot reach %s:%s: %s", target_host, target_port, exc)
            client_writer.close()
            return
        await asyncio.gather(_pipe(client_reader, upstream_writer), _pipe(upstream_reader, client_writer))

    server = await asyncio.start_server(handle, "127.0.0.1", listen_port)
    log.info("127.0.0.1:%s -> %s:%s", listen_port, target_host, target_port)
    return server
