"""Plan or install the UniFi BGP configuration from private network JSON on stdin."""

import argparse
from dataclasses import dataclass
import hashlib
import hmac
import http.client
import http.cookies
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[2]
LEGACY = '/proxy/network/api/s/default'
SITE = '/proxy/network/v2/api/site/default'
BGP = SITE + '/bgp/config'
DNS = SITE + '/static-dns'
NETWORKS = LEGACY + '/rest/networkconf'
ROUTES = LEGACY + '/rest/routing'
CLIENTS = LEGACY + '/rest/user'
STATIONS = LEGACY + '/stat/sta'
PRIVATE_NETWORKS = tuple(map(ipaddress.IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))
CONTROLLER_KEYS = ('access_url', 'access_certificate_sha256', 'username', 'password')


class RouterError(RuntimeError):
    pass


@dataclass(frozen=True)
class DesiredBGP:
    vip: ipaddress.IPv4Address
    lan: ipaddress.IPv4Interface
    payload: dict


def private_asn(value):
    if not re.fullmatch(r'[0-9]{1,10}', str(value)):
        raise RouterError('BGP ASNs must be private-use decimal numbers')
    asn = int(value)
    if not (64512 <= asn <= 65534 or 4200000000 <= asn <= 4294967294):
        raise RouterError('BGP ASNs must be private-use decimal numbers')
    return asn


def desired_bgp(settings):
    lan = ipaddress.IPv4Network(settings['LAN_CIDR'])
    vip = ipaddress.IPv4Address(settings['BGP_VIP'])
    router = ipaddress.IPv4Address(settings['BGP_ROUTER'])
    if not any(lan.subnet_of(private) for private in PRIVATE_NETWORKS):
        raise RouterError('BGP peering network must be private IPv4')
    if vip in lan or not any(vip in private for private in PRIVATE_NETWORKS):
        raise RouterError('BGP VIP must be a private IPv4 address outside the peering LAN')
    raw_peers = settings['BGP_NODES']
    peers = json.loads(raw_peers) if isinstance(raw_peers, str) else raw_peers
    if not isinstance(peers, list) or not 1 <= len(peers) <= 64 or not all(isinstance(peer, str) for peer in peers):
        raise RouterError('BGP nodes must be a list of individual IPv4 addresses')
    peers = sorted(map(ipaddress.IPv4Address, peers))
    hosts = [router, *peers]
    if len(set(hosts)) != len(hosts) or any(
        host not in lan or host in (lan.network_address, lan.broadcast_address) for host in hosts
    ):
        raise RouterError('The gateway and BGP nodes must be distinct host addresses on the peering LAN')
    cilium_asn = private_asn(settings['BGP_LOCAL_ASN'])
    gateway_asn = private_asn(settings['BGP_PEER_ASN'])
    if cilium_asn == gateway_asn:
        raise RouterError('The gateway and Cilium need distinct eBGP ASNs')

    lines = [f'router bgp {gateway_asn}', f' bgp router-id {router}', ' bgp ebgp-requires-policy']
    lines.extend(f' neighbor {peer} remote-as {cilium_asn}' for peer in peers)
    lines.extend((' !', ' address-family ipv4 unicast', f'  maximum-paths {len(peers)}'))
    for peer in peers:
        lines.extend((f'  neighbor {peer} activate', f'  neighbor {peer} route-map CILIUM-IN in',
                      f'  neighbor {peer} route-map CILIUM-OUT out'))
    lines.extend((' exit-address-family', 'exit', '!', f'ip prefix-list CILIUM-VIP seq 10 permit {vip}/32',
                  '!', 'route-map CILIUM-IN permit 10', ' match ip address prefix-list CILIUM-VIP',
                  'exit', '!', 'route-map CILIUM-OUT deny 10', 'exit', '!'))
    return DesiredBGP(vip, ipaddress.IPv4Interface(f'{router}/{lan.prefixlen}'), {
        'description': 'Cilium Gateway', 'enabled': True, 'uploaded_file_name': 'cilium.conf',
        'frr_bgpd_config': '\n'.join(lines) + '\n',
    })


class Controller:
    def __init__(self, values):
        self.url = urlsplit(values['access_url'])
        self.pin = values['access_certificate_sha256'].replace(':', '').lower()
        if self.url.scheme != 'https' or not self.url.hostname or not re.fullmatch(r'[0-9a-f]{64}', self.pin):
            raise RouterError('Invalid UniFi controller URL or certificate pin')
        self.headers = {}
        status, _, headers = self.request('POST', '/api/auth/login', {
            'username': values['username'], 'password': values['password'], 'rememberMe': False,
        })
        cookies = http.cookies.SimpleCookie()
        for key, value in headers:
            if key.lower() == 'set-cookie':
                cookies.load(value)
            if key.lower() == 'x-csrf-token':
                self.headers['X-CSRF-Token'] = value
        if status != 200 or 'TOKEN' not in cookies or 'X-CSRF-Token' not in self.headers:
            raise RouterError(f'UniFi login failed (HTTP {status})')
        self.headers['Cookie'] = '; '.join(f'{key}={value.value}' for key, value in cookies.items())

    def request(self, method, path, body=None):
        # Pin the local controller's leaf certificate before sending credentials or a session.
        connection = http.client.HTTPSConnection(self.url.hostname, self.url.port, timeout=20,
                                                 context=ssl._create_unverified_context())
        try:
            connection.connect()
            leaf = connection.sock.getpeercert(binary_form=True)
            if not hmac.compare_digest(hashlib.sha256(leaf).hexdigest(), self.pin):
                raise RouterError('UniFi certificate pin differs from Infisical')
            headers = {'Accept': 'application/json', **self.headers}
            if body is not None:
                headers['Content-Type'] = 'application/json'
                body = json.dumps(body).encode()
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, response.read(), response.getheaders()
        finally:
            connection.close()

    def get(self, path):
        status, body, _ = self.request('GET', path)
        if status != 200:
            raise RouterError(f'UniFi inventory read failed (HTTP {status})')
        data = json.loads(body)
        rows = data.get('data') if isinstance(data, dict) else data
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise RouterError('UniFi returned an unexpected inventory response')
        return rows

    def post(self, path, body):
        status, _, _ = self.request('POST', path, body)
        if not 200 <= status < 300:
            raise RouterError(f'UniFi rejected the BGP configuration (HTTP {status})')


def check_vip(controller, desired):
    vip = desired.vip
    peering_network_found = False
    for network in controller.get(NETWORKS):
        if network.get('ip_subnet'):
            interface = ipaddress.IPv4Interface(network['ip_subnet'])
            if vip in interface.network:
                raise RouterError('BGP VIP overlaps a UniFi network')
            peering_network_found |= interface == desired.lan and network.get('enabled', True)
        if network.get('dhcpd_enabled'):
            start, stop = map(ipaddress.IPv4Address, (network['dhcpd_start'], network['dhcpd_stop']))
            if start <= vip <= stop:
                raise RouterError('BGP VIP is inside a UniFi DHCP range')
    if not peering_network_found:
        raise RouterError('BGP_ROUTER does not match a UniFi gateway network')
    for route in controller.get(ROUTES):
        if route.get('enabled') and vip in ipaddress.ip_network(route['static-route_network'], strict=False):
            raise RouterError('BGP VIP overlaps a UniFi static route')
    for client in controller.get(CLIENTS) + controller.get(STATIONS):
        if str(vip) in (client.get('fixed_ip'), client.get('last_ip'), client.get('ip')):
            raise RouterError('BGP VIP is already associated with a UniFi client')
    if any(record.get('enabled') and record.get('record_type') == 'A' and record.get('value') == str(vip)
           for record in controller.get(DNS)):
        raise RouterError('BGP VIP already has a UniFi DNS record')


def matches_bgp(rows, desired):
    if not rows:
        return False
    config = rows[0].get('frr_bgpd_config')
    if (len(rows) == 1 and rows[0].get('enabled') is True and isinstance(config, str)
            and config.splitlines() == desired.payload['frr_bgpd_config'].splitlines()):
        return True
    raise RouterError('UniFi already has a different BGP configuration')


def configure(controller, desired, *, apply):
    if matches_bgp(controller.get(BGP), desired):
        return 'unchanged'
    check_vip(controller, desired)
    if not apply:
        return 'create'
    # The controller provides no revision header. Check the singleton again before posting.
    if matches_bgp(controller.get(BGP), desired):
        return 'unchanged'
    controller.post(BGP, desired.payload)
    confirmed = controller.get(BGP)
    try:
        if matches_bgp(confirmed, desired):
            return 'created'
    except RouterError:
        pass
    raise RouterError('UniFi did not confirm the requested BGP configuration')


def controller_credentials():
    env_args = ['--env', os.environ['INFISICAL_ENVIRONMENT']] if os.environ.get('INFISICAL_ENVIRONMENT') else []
    result = subprocess.run([
        'infisical', 'secrets', 'get', *CONTROLLER_KEYS, '--path', '/network/unifi', '--output', 'json',
        '--silent', '--include-imports=false', '--secret-overriding=false', '--expand=false', *env_args,
    ], cwd=ROOT, check=True, capture_output=True, timeout=30)
    return {row['secretKey']: row['secretValue'] for row in json.loads(result.stdout)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'apply'))
    args = parser.parse_args()
    try:
        desired = desired_bgp(json.load(sys.stdin))
        result = configure(Controller(controller_credentials()), desired, apply=args.action == 'apply')
    except RouterError as error:
        sys.exit(str(error))
    except (ValueError, TypeError, KeyError, OSError, http.client.HTTPException, subprocess.SubprocessError) as error:
        sys.exit(f'Failed to read private network or controller data ({type(error).__name__})')
    print({'create': 'UniFi BGP plan would create the Cilium Gateway configuration.',
           'created': 'UniFi confirmed the Cilium Gateway BGP configuration.',
           'unchanged': 'UniFi BGP configuration already matches.'}[result])


if __name__ == '__main__':
    main()
