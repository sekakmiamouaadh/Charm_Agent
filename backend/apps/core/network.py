"""Client IP trust rules shared by account and agent APIs."""
from ipaddress import ip_address, ip_network
from django.conf import settings

def client_ip(request):
    """Trust forwarded addresses only through explicitly configured proxy CIDRs."""
    def trusted(address):
        return any(address in ip_network(cidr) for cidr in settings.TRUSTED_PROXY_CIDRS)
    try:
        peer = ip_address(request.META.get('REMOTE_ADDR', ''))
    except ValueError:
        return 'unknown'
    if not trusted(peer):
        return str(peer)
    chain = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')
    try:
        for value in reversed(chain):
            address = ip_address(value.strip())
            if not trusted(address):
                return str(address)
    except ValueError:
        pass
    return str(peer)
