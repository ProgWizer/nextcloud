"""Explicit proxy configuration and credential-safe SOCKS5/HTTP CONNECT probes."""
import base64
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import time

PROXY_UID = 30000
LOCAL_PORT = 12345
CHAIN = 'TGBOT_EGRESS'
BYPASS = ('0.0.0.0/8','10.0.0.0/8','127.0.0.0/8','169.254.0.0/16',
          '172.16.0.0/12','192.168.0.0/16')


class ProxyError(RuntimeError):
    pass


class ProxyAuthError(ProxyError):
    pass


@dataclass(frozen=True, repr=False)
class Config:
    protocol: str
    host: str
    port: int
    username: str = ''
    password: str = ''


def parse_config(value):
    if not isinstance(value,dict) or set(value)-{'type','host','port','username','password'}:
        raise ProxyError('Invalid proxy configuration fields')
    protocol,host,port = value.get('type'),value.get('host'),value.get('port')
    if protocol not in {'socks5','http-connect'} or not isinstance(host,str) or not host or len(host)>253:
        raise ProxyError('Proxy type and host are required')
    try:
        host = host.encode('idna').decode('ascii')
    except UnicodeError:
        raise ProxyError('Invalid proxy hostname') from None
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*',host):
        raise ProxyError('Invalid proxy hostname')
    if type(port) is not int or not 1<=port<=65535:
        raise ProxyError('Invalid proxy port')
    credentials = [value.get('username',''),value.get('password','')]
    if any(not isinstance(item,str) or len(item.encode())>255 or any(ord(c)<32 or ord(c)==127 for c in item)
           for item in credentials) or bool(credentials[0])!=bool(credentials[1]):
        raise ProxyError('Invalid proxy credentials')
    return Config(protocol,host,port,*credentials)


def load_config(path):
    with Path(path).open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (os.name=='posix' and stat.S_IMODE(info.st_mode)&0o077):
            raise ProxyError('Proxy file must be private')
        raw = stream.read(16385)
    if len(raw)>16384:
        raise ProxyError('Proxy configuration is too large')
    try:
        return parse_config(json.loads(raw))
    except (ValueError,UnicodeError):
        raise ProxyError('Invalid proxy JSON') from None


def resolve_ipv4(config):
    values = socket.getaddrinfo(config.host,config.port,socket.AF_INET,socket.SOCK_STREAM)
    if not values:
        raise ProxyError('Proxy IPv4 address unavailable')
    return str(ipaddress.IPv4Address(values[0][4][0]))


def exact(stream,size,*,deadline=None):
    result = b''
    while len(result)<size:
        if deadline is not None:
            remaining = deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('Proxy handshake timeout')
            stream.settimeout(remaining)
        chunk = stream.recv(size-len(result))
        if not chunk:
            raise ProxyError('Proxy closed an incomplete response')
        result += chunk
    return result


def connect_tunnel(config,address,target,port,*,timeout=8):
    if (not isinstance(target,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*',target)
            or type(port) is not int or not 1<=port<=65535):
        raise ProxyError('Invalid probe target')
    stream = socket.create_connection((address,config.port),timeout=timeout)
    stream.settimeout(timeout)
    deadline = time.monotonic()+timeout
    def read(size):return exact(stream,size,deadline=deadline)
    try:
        if config.protocol=='socks5':
            method = 2 if config.username else 0
            stream.sendall(bytes([5,1,method]))
            if read(2)!=bytes([5,method]):
                raise ProxyAuthError('Proxy did not accept the configured authentication method')
            if method==2:
                user,password = config.username.encode(),config.password.encode()
                stream.sendall(bytes([1,len(user)])+user+bytes([len(password)])+password)
                if read(2)!=b'\x01\x00':
                    raise ProxyAuthError('Proxy authentication failed')
            try:
                destination = b'\x01'+ipaddress.IPv4Address(target).packed
            except ipaddress.AddressValueError:
                name = target.encode('idna')
                if len(name)>255:raise ProxyError('Probe target is too long')
                destination = bytes([3,len(name)])+name
            stream.sendall(b'\x05\x01\x00'+destination+port.to_bytes(2,'big'))
            response = read(4)
            if response[:3]!=b'\x05\x00\x00':
                raise ProxyError('Proxy did not establish the target connection')
            if response[3]==1:read(4)
            elif response[3]==4:read(16)
            elif response[3]==3:read(read(1)[0])
            else:raise ProxyError('Invalid SOCKS5 reply')
            read(2)
        else:
            headers = [f'CONNECT {target}:{port} HTTP/1.1',f'Host: {target}:{port}']
            if config.username:
                auth = base64.b64encode((config.username+':'+config.password).encode()).decode()
                headers.append('Proxy-Authorization: Basic '+auth)
            stream.sendall(('\r\n'.join(headers)+'\r\n\r\n').encode())
            response = b''
            while not response.endswith(b'\r\n\r\n'):
                if len(response)>=8192:raise ProxyError('Proxy headers are too large')
                response += read(1)
            status = response.split(b'\r\n',1)[0].split()
            if len(status)<2 or not status[0].startswith(b'HTTP/') or not status[1].isdigit():
                raise ProxyError('Invalid HTTP proxy response')
            code = int(status[1])
            if code==407:raise ProxyAuthError('Proxy authentication failed')
            if not 200<=code<300:raise ProxyError('Proxy did not establish the target connection')
        return stream
    except BaseException:
        stream.close()
        raise


def probe_telegram(config,address):
    stream = connect_tunnel(config,address,'api.telegram.org',443)
    with stream:
        with ssl.create_default_context().wrap_socket(stream,server_hostname='api.telegram.org') as tls:
            tls.sendall(b'HEAD / HTTP/1.1\r\nHost: api.telegram.org\r\nConnection: close\r\n\r\n')
            line = tls.recv(1024).split(b'\r\n',1)[0]
            if not re.match(rb'^HTTP/[0-9.]+ [1-5][0-9]{2}(?: |$)',line):
                raise ProxyError('Telegram HTTPS probe did not return HTTP')


def chain_rules(address):
    address = str(ipaddress.IPv4Address(address))
    rules = [['-m','owner','--uid-owner',str(PROXY_UID),'-j','RETURN'],
             ['-d',address+'/32','-j','RETURN']]
    rules += [['-d',network,'-j','RETURN'] for network in BYPASS]
    rules.append(['-p','tcp','-j','REDIRECT','--to-ports',str(LOCAL_PORT)])
    return rules
