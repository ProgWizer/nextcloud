"""Bounded TCP relay for Linux REDIRECT, with an explicit upstream proxy only."""
import asyncio
import ipaddress
import os
from pathlib import Path
import socket
import struct

from egress_transport import BYPASS,LOCAL_PORT,PROXY_UID,ProxyError,connect_tunnel,load_config,resolve_ipv4

MAX_CONNECTIONS = 128
IDLE_SECONDS = 900
SO_ORIGINAL_DST = 80


def destination(stream):
    original = stream.getsockopt(socket.SOL_IP,SO_ORIGINAL_DST,16)
    address,port = socket.inet_ntoa(original[4:8]),int.from_bytes(original[2:4],'big')
    if struct.unpack('H',original[:2])[0]!=socket.AF_INET or not port \
            or any(ipaddress.IPv4Address(address) in ipaddress.IPv4Network(network) for network in BYPASS):
        raise ProxyError('Invalid redirected destination')
    return address,port


async def pump(reader,writer):
    while data:=await asyncio.wait_for(reader.read(65536),IDLE_SECONDS):
        writer.write(data)
        await asyncio.wait_for(writer.drain(),IDLE_SECONDS)
    if writer.can_write_eof():
        writer.write_eof()
        await writer.drain()


async def serve(config,address):
    active = set()

    async def connection(reader,writer):
        task = asyncio.current_task()
        remote = None
        tunnel = None
        try:
            if len(active)>=MAX_CONNECTIONS:return
            active.add(task)
            target,port = destination(writer.get_extra_info('socket'))
            # The blocking handshake is bounded. Application bytes are held in
            # StreamReader until authorization and CONNECT both succeed.
            tunnel = await asyncio.to_thread(connect_tunnel,config,address,target,port)
            tunnel.setblocking(False)
            remote_reader,remote = await asyncio.open_connection(sock=tunnel)
            tunnel = None  # asyncio owns it now
            async with asyncio.TaskGroup() as group:
                group.create_task(pump(reader,remote))
                group.create_task(pump(remote_reader,writer))
        except Exception:
            # No upstream headers, credentials, endpoints or application bytes
            # enter logs. A failed tunnel has no direct connection fallback.
            pass
        finally:
            if tunnel is not None:tunnel.close()
            for output in (remote,writer):
                if output is not None:
                    output.close()
                    try:await asyncio.wait_for(output.wait_closed(),2)
                    except Exception:pass
            active.discard(task)

    server = await asyncio.start_server(connection,'127.0.0.1',LOCAL_PORT,limit=65536,backlog=128)
    async with server:
        await server.serve_forever()


def main(path=Path('/run/secrets/telegram-egress.json')):
    config = load_config(path)
    address = resolve_ipv4(config)
    if os.geteuid()!=0:raise ProxyError('Private proxy configuration requires root startup')
    # All outgoing relay sockets carry this UID and bypass only the relay's
    # own REDIRECT rule. The API runs as the base image's separate UID 101.
    os.setgroups([])
    os.setgid(PROXY_UID)
    os.setuid(PROXY_UID)
    asyncio.run(serve(config,address))


if __name__=='__main__':
    main()
