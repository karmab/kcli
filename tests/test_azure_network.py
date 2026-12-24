import unittest
from types import SimpleNamespace
from unittest.mock import Mock

try:
    from kvirt.providers.azure import Kazure
except ImportError as e:
    raise unittest.SkipTest(f'azure libraries not usable: {e}')

GATEWAY_ID = '/subscriptions/sub/resourceGroups/kcli/providers/Microsoft.Network/natGateways/nat-mynet'
OTHER_ID = '/subscriptions/sub/resourceGroups/kcli/providers/Microsoft.Network/natGateways/custom'


def subnet(name, cidr, gateway=None):
    gateway = SimpleNamespace(id=gateway) if gateway is not None else None
    return SimpleNamespace(name=name, address_prefix=cidr, address_prefixes=None, nat_gateway=gateway)


def make_provider(tags=None, subnets=(), gateways=()):
    provider = object.__new__(Kazure)
    provider.resource_group = 'kcli'
    provider.location = 'westus'
    provider.debug = False
    client = provider.network_client = Mock()
    client.virtual_networks.list.return_value = [SimpleNamespace(name='mynet', tags=tags)]
    client.subnets.list.return_value = list(subnets)
    client.nat_gateways.list.return_value = [SimpleNamespace(name=n, id=i) for n, i in gateways]
    client.nat_gateways.begin_create_or_update.return_value.result.return_value.id = GATEWAY_ID
    return provider


def sent_subnets(provider):
    """Return the nat gateway sent to azure for each updated subnet"""
    calls = provider.network_client.subnets.begin_create_or_update.call_args_list
    return {c.args[2]: c.args[3].nat_gateway for c in calls}


class TestUpdateNetwork(unittest.TestCase):
    def test_plan_keeps_other_tags(self):
        provider = make_provider(tags={'plan': 'kvirt', 'owner': 'me'})
        self.assertEqual(provider.update_network('mynet', plan='newplan'), {'result': 'success'})
        vnets = provider.network_client.virtual_networks
        vnets.update_tags.assert_called_once_with('kcli', 'mynet', {'tags': {'plan': 'newplan', 'owner': 'me'}})
        vnets.begin_create_or_update.assert_not_called()
        self.assertEqual(sent_subnets(provider), {})

    def test_plan_without_existing_tags(self):
        provider = make_provider(tags=None)
        provider.update_network('mynet', plan='newplan')
        provider.network_client.virtual_networks.update_tags.assert_called_once_with('kcli', 'mynet',
                                                                                     {'tags': {'plan': 'newplan'}})

    def test_unknown_network(self):
        provider = make_provider()
        self.assertEqual(provider.update_network('other', plan='newplan'),
                         {'result': 'failure', 'reason': 'Network other not found'})
        provider.network_client.virtual_networks.update_tags.assert_not_called()

    def test_isolated_uses_nat_gateway(self):
        subnets = [subnet('s1', '10.0.0.0/24'), subnet('s2', '10.0.1.0/24', OTHER_ID), subnet('s3', 'fd00::/64')]
        provider = make_provider(subnets=subnets, gateways=[('nat-mynet', GATEWAY_ID)])
        self.assertEqual(provider.update_network('mynet', nat=False), {'result': 'success'})
        self.assertEqual(sent_subnets(provider), {'s1': {'id': GATEWAY_ID}})
        provider.network_client.virtual_networks.update_tags.assert_not_called()

    def test_isolated_without_nat_gateway(self):
        provider = make_provider(subnets=[subnet('s1', '10.0.0.0/24')])
        self.assertEqual(provider.update_network('mynet', nat=False, plan='newplan'),
                         {'result': 'failure', 'reason': 'Nat gateway nat-mynet not found'})
        self.assertEqual(sent_subnets(provider), {})
        provider.network_client.virtual_networks.update_tags.assert_not_called()

    def test_nat_only_removes_gateway_of_the_network(self):
        subnets = [subnet('s1', '10.0.0.0/24', GATEWAY_ID), subnet('s2', '10.0.1.0/24', OTHER_ID)]
        provider = make_provider(subnets=subnets)
        self.assertEqual(provider.update_network('mynet', nat=True), {'result': 'success'})
        self.assertEqual(sent_subnets(provider), {'s1': None})


class TestCreateNetwork(unittest.TestCase):
    def first_subnet(self, nat):
        provider = make_provider()
        self.assertEqual(provider.create_network('mynet', cidr='10.0.0.0/16', nat=nat), {'result': 'success'})
        return provider.network_client.subnets.begin_create_or_update.call_args.args[3]

    def test_first_subnet_of_isolated_network_uses_nat_gateway(self):
        self.assertEqual(self.first_subnet(nat=False)['nat_gateway'], {'id': GATEWAY_ID})

    def test_first_subnet_of_other_networks_has_no_nat_gateway(self):
        self.assertNotIn('nat_gateway', self.first_subnet(nat=True))


if __name__ == '__main__':
    unittest.main()
