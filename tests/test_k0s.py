import ast
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from jinja2 import Environment, FileSystemLoader, StrictUndefined
import yaml

from kvirt.baseconfig import Kbaseconfig
from kvirt.cluster import k0s
from kvirt.config import Kconfig
from kvirt.jinjafilters import jinjafilters


REPO_ROOT = Path(__file__).resolve().parents[1]
K0S_DIR = REPO_ROOT / 'kvirt/cluster/k0s'


def _make_env(has_manifests=False):
    env = Environment(loader=FileSystemLoader(str(K0S_DIR)), undefined=StrictUndefined)
    env.filters.update(jinjafilters.jinjafilters)
    env.filters['kcli_info'] = lambda name, key, client=None: '192.168.122.11'
    env.filters['find_manifests'] = lambda path: has_manifests
    return env


def _base_vars(**overrides):
    data = yaml.safe_load((K0S_DIR / 'kcli_default.yml').read_text())
    data.update({
        'config_type': 'kvm',
        'config_pool': 'default',
        'client': 'local',
        'name': 'myk0s-ctlplane-0',
        'first_ip': '192.168.122.10',
        'scale': False,
        'auth_pass': 'abc12',
    })
    data.update(overrides)
    return data


def _mock_config(provider='kvm'):
    cfg = MagicMock()
    cfg.type = provider
    cfg.client = 'local'
    cfg.tunnel = False
    cfg.tunnelhost = None
    cfg.tunnelport = 22
    cfg.tunneluser = 'root'
    cfg.vmrules = []
    cfg.vmrules_strict = False
    cfg.k.info_network.return_value = {'type': 'routed', 'cidr': '192.168.122.0/24'}
    cfg.k.info.return_value = {'ip': '192.168.122.10', 'status': 'up'}
    cfg.k.get_vpcid_of_vm.return_value = 'vpc-12345'
    cfg.plan.return_value = {'result': 'success', 'newvms': ['vm-1'], 'existingvms': []}
    cfg.list_loadbalancers.return_value = []
    cfg.process_inputfile.return_value = 'apiVersion: apps/v1\nkind: Deployment\n'
    return cfg


def _write_params(tmpdir, cluster, params, tokens=True):
    clusterdir = os.path.join(tmpdir, f'.kcli/clusters/{cluster}')
    os.makedirs(os.path.join(clusterdir, 'auth'), exist_ok=True)
    with open(os.path.join(clusterdir, 'kcli_parameters.yml'), 'w') as f:
        yaml.safe_dump(params, f)
    if tokens:
        for role in ['controller', 'worker']:
            with open(os.path.join(clusterdir, f'auth/{role}-token'), 'w') as f:
                f.write(f'old-{role}-token\n')
    return clusterdir


class TestK0sTemplates(unittest.TestCase):
    def setUp(self):
        self.env = _make_env()

    def _render_script(self, template, env=None, **overrides):
        script = (env or self.env).get_template(template).render(**_base_vars(**overrides))
        result = subprocess.run(['bash', '-n'], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, f"bash -n failed for {template}: {result.stderr}")
        return script

    def _k0s_configs(self, **overrides):
        configs = []
        for template, name in [('bootstrap.sh', 'myk0s-ctlplane-0'), ('join.sh', 'myk0s-ctlplane-1')]:
            script = self._render_script(template, name=name, **overrides)
            raw = script.split('cat <<EOF > /etc/k0s/k0s.yaml\n')[1].split('\nEOF\n')[0]
            configs.append(yaml.safe_load(raw)['spec'])
        return configs

    def test_default_yaml_parses(self):
        defaults = yaml.safe_load((K0S_DIR / 'kcli_default.yml').read_text())
        self.assertEqual(defaults['cluster'], 'myk0s')
        self.assertEqual(defaults['sdn'], 'kuberouter')
        self.assertEqual(defaults['ctlplanes'], 1)
        self.assertEqual(defaults['workers'], 0)
        self.assertFalse(defaults['enable_worker'])
        self.assertFalse(defaults['no_taints'])
        self.assertEqual(defaults['token_expiry'], '0s')

    def test_single_node_templates_and_scripts(self):
        ctx = _base_vars(ctlplanes=1, workers=0, api_ip=None)
        bootstrap_yml = yaml.safe_load(self.env.get_template('bootstrap.yml').render(**ctx))
        vm = bootstrap_yml['myk0s-ctlplane-0']
        self.assertTrue(vm['wait'])
        self.assertNotIn('keepalived.conf', vm['files'])
        self.assertNotIn('keepalived.sh', vm['files'])
        origins = [f['origin'] for f in vm['finishfiles']]
        self.assertEqual(origins, ['/root/kubeconfig', '/root/controller-token', '/root/worker-token'])

        bootstrap_sh = self._render_script('bootstrap.sh', ctlplanes=1, workers=0, api_ip=None)
        self.assertIn('k0s install controller -c /etc/k0s/k0s.yaml --enable-worker --no-taints', bootstrap_sh)
        self.assertNotIn('externalAddress:', bootstrap_sh)
        self.assertIn('provider: kuberouter', bootstrap_sh)
        self.assertIn('test -s /root/controller-token\ntest -s /root/worker-token', bootstrap_sh)
        self.assertNotIn('| head -1', bootstrap_sh)
        self.assertNotIn('grep -v secondary', bootstrap_sh)

        deploy_sh = self._render_script('deploy.sh', ctlplanes=1, workers=0, api_ip=None)
        self.assertNotIn('keepalived.sh', deploy_sh)
        self.assertIn('bash /root/bootstrap.sh', deploy_sh)

    def test_ha_onprem_templates_and_scripts(self):
        ha_args = dict(ctlplanes=3, workers=2, api_ip='192.168.122.250', virtual_router_id=42, sdn='calico',
                       extra_ctlplane_args=['--debug'], extra_worker_args=['--kubelet-extra-args=--max-pods=110'])
        ctx = _base_vars(**ha_args)
        vm0 = yaml.safe_load(self.env.get_template('bootstrap.yml').render(**ctx))['myk0s-ctlplane-0']
        self.assertIn('keepalived.conf', vm0['files'])
        self.assertIn('keepalived.sh', vm0['files'])

        for spec in self._k0s_configs(**ha_args):
            self.assertNotIn('nodeLocalLoadBalancing', spec['network'])
            self.assertEqual(spec['api']['externalAddress'], '${API_IP}')
            self.assertEqual(spec['network']['provider'], 'calico')

        bootstrap_sh = self._render_script('bootstrap.sh', **ha_args)
        self.assertIn('--debug', bootstrap_sh)
        self.assertNotIn('--enable-worker', bootstrap_sh)

        ctlplanes_yml = yaml.safe_load(self.env.get_template('ctlplanes.yml').render(**ctx))
        self.assertEqual(set(ctlplanes_yml.keys()), {'myk0s-ctlplane-1', 'myk0s-ctlplane-2'})
        token_entry = [f for f in ctlplanes_yml['myk0s-ctlplane-1']['files'] if isinstance(f, dict)][0]
        self.assertEqual(token_entry['path'], '/root/token')
        self.assertTrue(token_entry['origin'].endswith('/auth/controller-token'))
        self.assertFalse(token_entry['render'])

        workers_yml = yaml.safe_load(self.env.get_template('workers.yml').render(**ctx))
        self.assertEqual(set(workers_yml.keys()), {'myk0s-worker-0', 'myk0s-worker-1'})
        wtoken_entry = [f for f in workers_yml['myk0s-worker-0']['files'] if isinstance(f, dict)][0]
        self.assertEqual(wtoken_entry['path'], '/root/token')
        self.assertTrue(wtoken_entry['origin'].endswith('/auth/worker-token'))
        self.assertFalse(wtoken_entry['render'])

        ctl_join = self._render_script('join.sh', name='myk0s-ctlplane-1', **ha_args)
        self.assertIn('k0s install controller -c /etc/k0s/k0s.yaml --token-file /root/token --debug', ctl_join)
        self.assertNotIn('--enable-worker', ctl_join)

        wrk_join = self._render_script('join.sh', name='myk0s-worker-0', **ha_args)
        self.assertIn('k0s install worker --token-file /root/token --kubelet-extra-args=--max-pods=110', wrk_join)

        keepalived_0 = self.env.get_template('keepalived.conf').render(**ctx)
        self.assertIn('-fkLs https://127.0.0.1:6443/readyz', keepalived_0)
        self.assertIn('priority 102', keepalived_0)
        self.assertIn('virtual_router_id 42', keepalived_0)
        self.assertIn('192.168.122.250/NETMASK', keepalived_0)

        keepalived_1 = self.env.get_template('keepalived.conf').render(
            **_base_vars(name='myk0s-ctlplane-1', api_ip='192.168.122.250', virtual_router_id=42))
        self.assertIn('priority 101', keepalived_1)

        keepalived_sh = self._render_script('keepalived.sh', **ha_args)
        self.assertNotIn('| head -1', keepalived_sh)

    def test_cloud_lb_nllb_sslip_manifests_and_sdn_variants(self):
        cloud_args = dict(config_type='aws', ctlplanes=3, workers=2, cloud_lb=True,
                          api_ip='api.myk0s.karmalabs.corp', sdn='cilium', version='v1.32.2+k0s.0',
                          enable_worker=True, no_taints=False)
        lb = yaml.safe_load(self.env.get_template('cloud_lb_api.yml').render(**_base_vars(**cloud_args)))['api.myk0s']
        self.assertEqual(lb['ports'], [6443])
        self.assertEqual(lb['vms'], ['myk0s-ctlplane-0', 'myk0s-ctlplane-1', 'myk0s-ctlplane-2'])

        bootstrap_sh = self._render_script('bootstrap.sh', **cloud_args)
        self.assertIn('K0S_VERSION=v1.32.2+k0s.0 sh', bootstrap_sh)
        self.assertIn('provider: custom', bootstrap_sh)
        self.assertIn('cilium install', bootstrap_sh)
        self.assertIn('--enable-worker', bootstrap_sh)
        self.assertNotIn('--no-taints', bootstrap_sh)

        # Node-local load balancing enabled across cloud providers without externalAddress
        for provider in k0s.cloud_providers:
            for spec in self._k0s_configs(config_type=provider, ctlplanes=3, workers=2, cloud_lb=True,
                                          api_ip='api.myk0s.karmalabs.corp'):
                self.assertTrue(spec['network']['nodeLocalLoadBalancing']['enabled'])
                self.assertNotIn('externalAddress', spec['api'])
                self.assertIn('api.myk0s.karmalabs.corp', spec['api']['sans'])

        # Single-node cloud_lb=True and cloud_api_internal
        single_lb_sh = self._render_script('bootstrap.sh', config_type='aws', ctlplanes=1, workers=0, cloud_lb=True,
                                           api_ip='api.myk0s.karmalabs.corp')
        self.assertIn('API_IP=api.myk0s.karmalabs.corp', single_lb_sh)

        internal_host = self._render_script('bootstrap.sh', config_type='aws', ctlplanes=3, workers=0, cloud_lb=True,
                                            cloud_api_internal=True, api_ip='api.myk0s.karmalabs.corp')
        self.assertEqual(internal_host.count('echo "${NODE_IP} api.myk0s.karmalabs.corp" >> /etc/hosts'), 1)

        internal_ip = self._render_script('bootstrap.sh', config_type='aws', ctlplanes=3, workers=0, cloud_lb=True,
                                          cloud_api_internal=True, api_ip='10.0.0.100')
        self.assertIn('API_IP=10.0.0.100', internal_ip)
        self.assertNotIn('/etc/hosts', internal_ip)

        # sslip includes both sslip DNS and raw api_ip in SANs
        sslip_sh = self._render_script('bootstrap.sh', ctlplanes=3, workers=0, api_ip='192.168.122.250', sslip=True)
        self.assertIn('API_IP=api.192-168-122-250.sslip.io', sslip_sh)
        self.assertIn('- 192.168.122.250', sslip_sh)

        # sdn=none, manifests dir, extra_scripts basename
        env_manifests = _make_env(has_manifests=True)
        none_args = dict(sdn='none', ctlplanes=1, workers=0, extra_scripts=['scripts/custom.sh'])
        none_sh = self._render_script('bootstrap.sh', **none_args)
        self.assertIn('provider: custom', none_sh)
        self.assertNotIn('cilium install', none_sh)
        files = yaml.safe_load(
            env_manifests.get_template('bootstrap.yml').render(**_base_vars(**none_args))
        )['myk0s-ctlplane-0']['files']
        self.assertIn('scripts/custom.sh', files)
        self.assertTrue(any(isinstance(f, dict) and f.get('path') == '/root/manifests' for f in files))
        self.assertIn('bash /root/custom.sh', self._render_script('deploy.sh', **none_args))

        # Scale recreating ctlplane-0 runs join.sh targeting ctlplane-1
        recreate = dict(name='myk0s-ctlplane-0', scale=True, ctlplanes=3, workers=0, api_ip=None)
        self.assertIn('bash /root/join.sh', self._render_script('deploy.sh', **recreate))
        self.assertIn('echo "192.168.122.11 api.myk0s.karmalabs.corp" >> /etc/hosts',
                      self._render_script('join.sh', **recreate))

    def test_kubeconfig_server_rewrite(self):
        api = 'api.myk0s.karmalabs.corp'
        for config, expected in [({'config_type': 'aws', 'cloud_lb': True, 'ctlplanes': 3, 'api_ip': api}, api),
                                 ({'config_type': 'aws', 'cloud_lb': False}, '54.1.2.3'),
                                 ({'ctlplanes': 3, 'api_ip': '192.168.122.250'}, '192.168.122.250')]:
            script = self._render_script('bootstrap.sh', **config)
            rewrite = [line for line in script.splitlines() if line.startswith('sed') and 'server:' in line][0]
            with tempfile.TemporaryDirectory() as tmpdir:
                kubeconfig = os.path.join(tmpdir, 'kubeconfig')
                Path(kubeconfig).write_text('    server: https://10.0.0.5:6443\n  name: local\n')
                subprocess.run(['bash', '-euc', rewrite.replace('/root/kubeconfig', kubeconfig)], check=True,
                               env={'PATH': os.environ['PATH'], 'API_IP': expected})
                self.assertEqual(Path(kubeconfig).read_text(), f'    server: https://{expected}:6443\n  name: local\n')

    def test_join_role_detection_and_hosts_pinning(self):
        worker_script = self._render_script('join.sh', cluster='ctlplane-lab', name='ctlplane-lab-worker-0',
                                            ctlplanes=1, workers=1, api_ip=None, extra_ctlplane_args=['--debug'])
        self.assertIn('k0s install worker --token-file /root/token\n', worker_script)
        self.assertNotIn('k0s install controller', worker_script)
        self.assertNotIn('--debug', worker_script)

        ctl_script = self._render_script('join.sh', cluster='worker-pool', name='worker-pool-ctlplane-1',
                                         ctlplanes=3, workers=2, api_ip='192.168.122.250',
                                         extra_worker_args=['--labels=foo=bar'], extra_ctlplane_args=['--debug'])
        self.assertIn('k0s install controller -c /etc/k0s/k0s.yaml --token-file /root/token --debug', ctl_script)
        self.assertNotIn('--labels=foo=bar', ctl_script)

        prefix_script = self._render_script('join.sh', cluster='ctlplane-0x', name='ctlplane-0x-worker-0',
                                            scale=True, ctlplanes=3, workers=1, api_ip=None)
        self.assertIn('echo "192.168.122.10 api.ctlplane-0x.karmalabs.corp" >> /etc/hosts', prefix_script)
        self.assertNotIn('192.168.122.11', prefix_script)

        # Cloud LB nodes rely on NLLB and do not pin /etc/hosts; cloud without LB still pins first_ip
        for name in ['myk0s-worker-0', 'myk0s-ctlplane-0', 'myk0s-ctlplane-1']:
            for extra in [{}, {'scale': True}, {'cloud_dns': True}, {'api_ip': '10.0.0.50'}]:
                params = {'config_type': 'aws', 'ctlplanes': 3, 'workers': 2, 'cloud_lb': True,
                          'api_ip': 'api.myk0s.karmalabs.corp', 'name': name}
                params.update(extra)
                script = self._render_script('join.sh', **params)
                self.assertNotIn('/etc/hosts', script)

        no_lb_script = self._render_script('join.sh', config_type='aws', ctlplanes=1, workers=2, cloud_lb=False,
                                           api_ip=None, name='myk0s-worker-0')
        self.assertIn('echo "192.168.122.10 api.myk0s.karmalabs.corp" >> /etc/hosts', no_lb_script)


class TestK0sLifecycle(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.chdir, str(REPO_ROOT))

    def test_normalize_version(self):
        for value, expected in [('1.30.2+k0s.0', 'v1.30.2+k0s.0'), ('v1.30.2+k0s.0', 'v1.30.2+k0s.0'), (1.3, 'v1.3')]:
            data = {'version': value}
            self.assertEqual(k0s._normalize_version(data), expected)
            self.assertEqual(data['version'], expected)
        for value in [None, '']:
            data = {'version': value}
            self.assertFalse(k0s._normalize_version(data))
            self.assertEqual(data['version'], value)
        self.assertIsNone(k0s._normalize_version({}))

    def test_create_validation_errors(self):
        cfg = _mock_config()
        with patch.object(k0s, 'get_ssh_pub_key', return_value=None):
            res = k0s.create(cfg, str(K0S_DIR), 'testk0s', {})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('public key', res['reason'])

        with patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'):
            for overrides, snippet in [
                ({'sdn': 'invalid-cni'}, 'Invalid sdn'),
                ({'ctlplanes': 0}, 'Invalid number of ctlplanes'),
                ({'ctlplanes': -1}, 'Invalid number of ctlplanes'),
                ({'ctlplanes': 1, 'api_ip': 'fd00::5'}, 'IPv6'),
            ]:
                res = k0s.create(cfg, str(K0S_DIR), 'testk0s', overrides)
                self.assertEqual(res['result'], 'failure')
                self.assertIn(snippet, res['reason'])

            cfg_nonet = _mock_config()
            cfg_nonet.k.info_network.return_value = {}
            res_nonet = k0s.create(cfg_nonet, str(K0S_DIR), 'testk0s', {'ctlplanes': 3})
            self.assertIn('Issue getting network', res_nonet['reason'])

            cfg_nacidr = _mock_config()
            cfg_nacidr.k.info_network.return_value = {'type': 'routed', 'cidr': 'N/A'}
            self.assertIn('api_ip', k0s.create(cfg_nacidr, str(K0S_DIR), 'testk0s', {'ctlplanes': 3})['reason'])

            cfg_v6 = _mock_config()
            cfg_v6.k.info_network.return_value = {'type': 'routed', 'cidr': 'fd00::/64'}
            with patch.object(k0s, 'get_new_vip') as mock_vip:
                res_v6 = k0s.create(cfg_v6, str(K0S_DIR), 'v6k0s', {'ctlplanes': 3})
            self.assertEqual(res_v6['result'], 'failure')
            self.assertIn('IPv6', res_v6['reason'])
            mock_vip.assert_not_called()

            cfg_bridge = _mock_config(provider='vsphere')
            cfg_bridge.k.info_network.return_value = {'type': 'bridged', 'cidr': 'N/A'}
            self.assertIn('define api_ip', k0s.create(cfg_bridge, str(K0S_DIR), 'testk0s', {'ctlplanes': 3})['reason'])

            with tempfile.TemporaryDirectory() as tmpdir:
                os.makedirs(os.path.join(tmpdir, '.kcli/clusters/existing'), exist_ok=True)
                with patch.dict(os.environ, {'HOME': tmpdir}):
                    self.assertIn('--force', k0s.create(cfg, str(K0S_DIR), 'existing', {})['reason'])

            aws_cfg = _mock_config(provider='aws')
            res_aws = k0s.create(aws_cfg, str(K0S_DIR), 'testk0s', {'ctlplanes': 3, 'cloud_lb': False})
            self.assertEqual(res_aws['result'], 'failure')
            self.assertIn('cloud_lb', res_aws['reason'])

    def test_create_topologies_and_params_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, '.kcli'), exist_ok=True)
            cfg = _mock_config()
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'get_new_vip', return_value=None), \
                 patch.object(k0s, '_wait_for_controllers', return_value=True) as mock_wait_ctl, \
                 patch.object(k0s, 'wait_for_nodes', return_value=True) as mock_wait, \
                 patch.object(k0s, 'call') as mock_call:
                # Single-node waits for 1 node and persists defaults
                self.assertEqual(k0s.create(cfg, str(K0S_DIR), 'single-k0s', {})['result'], 'success')
                mock_wait_ctl.assert_not_called()
                mock_wait.assert_called_once_with(1)
                with open(os.path.join(tmpdir, '.kcli/clusters/single-k0s/kcli_parameters.yml')) as f:
                    p0 = yaml.safe_load(f)
                self.assertEqual((p0['ctlplanes'], p0['workers'], p0['domain'], p0['network']),
                                 (1, 0, 'karmalabs.corp', 'default'))
                self.assertIsNone(p0['api_ip'])
                self.assertFalse(p0['cloud_lb'])

                # Dedicated HA waits for 3 etcd ctlplanes + 2 workers and persists normalized version
                mock_wait.reset_mock()
                mock_wait_ctl.reset_mock()
                mock_call.reset_mock()
                res = k0s.create(cfg, str(K0S_DIR), 'ha-dedicated',
                                 {'ctlplanes': 3, 'workers': 2, 'version': '1.32.2+k0s.0'})
                self.assertEqual(res['result'], 'success')
                mock_wait_ctl.assert_called_once_with(cfg, 'ha-dedicated', 3)
                mock_wait.assert_called_once_with(2)
                mock_call.assert_called_once()
                with open(os.path.join(tmpdir, '.kcli/clusters/ha-dedicated/kcli_parameters.yml')) as f:
                    params = yaml.safe_load(f)
                self.assertEqual(params['kubetype'], 'k0s')
                self.assertEqual(params['version'], 'v1.32.2+k0s.0')
                self.assertEqual(params['api_ip'], '192.168.122.253')
                self.assertTrue(params['automatic_api_ip'])

                # Mixed HA (enable_worker=True) waits for all 5 nodes via kubectl
                mock_wait.reset_mock()
                mock_wait_ctl.reset_mock()
                res2 = k0s.create(cfg, str(K0S_DIR), 'ha-mixed',
                                  {'ctlplanes': 3, 'workers': 2, 'enable_worker': True})
                self.assertEqual(res2['result'], 'success')
                mock_wait_ctl.assert_not_called()
                mock_wait.assert_called_once_with(5)

    def test_create_cloud_features_async_timeout_and_kubevirt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, '.kcli'), exist_ok=True)
            aws_cfg = _mock_config(provider='aws')
            aws_cfg.list_loadbalancers.return_value = [['api-aws-k0s', 'api-aws-k0s.us-east-1.elb.amazonaws.com']]
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'gethostbyname', return_value='54.1.2.3') as mock_resolve, \
                 patch.object(k0s, '_wait_for_controllers', return_value=True), \
                 patch.object(k0s, 'wait_for_nodes', return_value=True), \
                 patch.object(k0s, 'update_etc_hosts') as mock_hosts, \
                 patch.object(k0s, 'deploy_cloud_storage') as mock_storage, \
                 patch.object(k0s, 'call') as mock_call:
                res = k0s.create(aws_cfg, str(K0S_DIR), 'aws-k0s',
                                 {'ctlplanes': 3, 'workers': 2, 'cloud_lb': True, 'autoscale': True,
                                  'cloud_storage': True, 'autolabel': True})
                self.assertEqual(res['result'], 'success')
                mock_resolve.assert_called_once_with('api-aws-k0s.us-east-1.elb.amazonaws.com')
                mock_hosts.assert_called_once_with('aws-k0s', 'karmalabs.corp', '54.1.2.3')
                mock_storage.assert_called_once_with(aws_cfg, 'aws-k0s')
                aws_cfg.import_in_kube.assert_called_once()
                self.assertEqual(mock_call.call_count, 2)

            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'wait_for_nodes', return_value=False):
                res_to = k0s.create(aws_cfg, str(K0S_DIR), 'aws-timeout',
                                    {'ctlplanes': 1, 'workers': 1, 'cloud_lb': False})
                self.assertEqual(res_to['result'], 'failure')
                self.assertIn('Timeout', res_to['reason'])

            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'wait_for_nodes') as mock_wait:
                res_async = k0s.create(aws_cfg, str(K0S_DIR), 'aws-async',
                                       {'ctlplanes': 1, 'workers': 0, 'async': True})
                self.assertEqual(res_async['result'], 'success')
                mock_wait.assert_not_called()

            kv_cfg = _mock_config(provider='kubevirt')
            kv_cfg.k.namespace = 'default'
            kv_cfg.k.access_mode = 'LoadBalancer'
            kv_cfg.k.create_service.return_value = '10.96.0.50'
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'wait_for_nodes', return_value=True), \
                 patch.object(k0s, 'call'):
                self.assertEqual(k0s.create(kv_cfg, str(K0S_DIR), 'kv-k0s', {'ctlplanes': 3})['result'], 'success')
                self.assertTrue(kv_cfg.plan.call_args.kwargs['overrides']['api_service'])
                kv_cfg.k.create_service.assert_called_once_with(
                    'kv-k0s-api', 'default', {'kcli/plan': 'kv-k0s', 'kcli/role': 'ctlplane'},
                    _type='LoadBalancer', ports=[6443, 8132, 8133, 9443]
                )

    def test_kubevirt_service_does_not_start_keepalived(self):
        ctx = _base_vars(config_type='kubevirt', ctlplanes=3, api_ip='10.96.0.50', api_service=True)
        env = _make_env()
        for name in ('bootstrap.yml', 'ctlplanes.yml', 'deploy.sh'):
            self.assertNotIn('keepalived', env.get_template(name).render(**ctx))

    def test_join_token_reuse_expiry_and_ctlplane_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            clusterdir = _write_params(tmpdir, 'tk0s', {'cluster': 'tk0s'})
            token_path = os.path.join(clusterdir, 'auth/worker-token')
            cfg = _mock_config()

            # Non-expiring tokens are reused
            for expiry in ['0s', '0', None]:
                with patch.object(k0s, 'ssh') as mock_ssh:
                    self.assertTrue(k0s._ensure_join_token(cfg, 'tk0s', 'workers', clusterdir, token_expiry=expiry))
                    mock_ssh.assert_not_called()
                self.assertEqual(Path(token_path).read_text().strip(), 'old-worker-token')

            # Expiring tokens or reuse=False always mint a fresh token
            pipe = MagicMock()
            pipe.read.return_value = 'fresh-worker-token\n'
            for expiry, reuse in [('24h', True), ('0s', False)]:
                with patch.object(k0s, '_ssh_credentials', return_value=('root', '192.168.122.10', None)), \
                     patch.object(k0s, 'ssh', return_value='ssh') as mock_ssh, \
                     patch('os.popen', return_value=pipe):
                    self.assertTrue(k0s._ensure_join_token(cfg, 'tk0s', 'workers', clusterdir,
                                                           token_expiry=expiry, reuse=reuse))
                self.assertIn(f'--expiry={expiry}', mock_ssh.call_args.kwargs['cmd'])
                self.assertEqual(Path(token_path).read_text().strip(), 'fresh-worker-token')

            # Prefers RUNNING cloud state over TERMINATED and falls through failing controllers
            os.remove(token_path)
            gcp_cfg = _mock_config(provider='gcp')
            gcp_cfg.k.info.side_effect = lambda name: (
                {'status': 'TERMINATED'} if name.endswith('-0') else {'status': 'RUNNING'}
            )
            pipes = [MagicMock(), MagicMock()]
            pipes[0].read.return_value = ''
            pipes[1].read.return_value = 'ctl2-token\n'
            creds = [('root', '10.0.0.3', None), ('root', '10.0.0.4', None)]
            with patch.object(k0s, '_ssh_credentials', side_effect=creds) as mock_creds, \
                 patch.object(k0s, 'ssh', return_value='ssh') as mock_ssh, \
                 patch('os.popen', side_effect=pipes):
                self.assertTrue(k0s._ensure_join_token(gcp_cfg, 'tk0s', 'workers', clusterdir,
                                                       ctlplanes=3, token_expiry=None))
            self.assertEqual([c.args[1] for c in mock_creds.call_args_list], ['tk0s-ctlplane-1', 'tk0s-ctlplane-2'])
            self.assertIn('--expiry=0s', mock_ssh.call_args.kwargs['cmd'])
            self.assertEqual(Path(token_path).read_text().strip(), 'ctl2-token')

            # Returns False when no controller yields a token
            os.remove(token_path)
            empty = MagicMock()
            empty.read.return_value = ''
            with patch.object(k0s, '_ssh_credentials', return_value=('root', '192.168.122.10', None)), \
                 patch.object(k0s, 'ssh', return_value='ssh'), \
                 patch('os.popen', return_value=empty):
                self.assertFalse(k0s._ensure_join_token(cfg, 'tk0s', 'workers', clusterdir))

    def test_scale_version_vmrules_and_cloud_lb(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Normalizes stored raw version and applies vmrules_strict
            _write_params(tmpdir, 'myk0s', {'cluster': 'myk0s', 'kubetype': 'k0s', 'ctlplanes': 1, 'workers': 1,
                                            'first_ip': '192.168.122.10', 'version': '1.30.2+k0s.0'})
            cfg = _mock_config()
            cfg.vmrules = [{'myk0s-worker-0': {}}, {'myk0s-worker-1': {}}]
            cfg.vmrules_strict = True
            with patch.dict(os.environ, {'HOME': tmpdir}):
                res = k0s.scale(cfg, str(K0S_DIR), 'myk0s', {'workers': 5})
            self.assertEqual(res['result'], 'success')
            passed = cfg.plan.call_args.kwargs['overrides']
            self.assertEqual(passed['version'], 'v1.30.2+k0s.0')
            self.assertEqual(passed['workers'], 2)
            self.assertEqual(passed['vmrules_names'], ['myk0s-worker-0', 'myk0s-worker-1'])

            # Cloud ctlplane scaling without LB fails (explicit and legacy), worker-only scaling succeeds
            gcp_cfg = _mock_config(provider='gcp')
            for stored in [{'cluster': 'gk0s', 'kubetype': 'k0s', 'ctlplanes': 1, 'workers': 0,
                            'first_ip': '10.0.0.2', 'cloud_lb': False},
                           {'cluster': 'gk0s', 'kubetype': 'k0s', 'ctlplanes': 1, 'workers': 0,
                            'first_ip': '10.0.0.2'}]:
                _write_params(tmpdir, 'gk0s', stored)
                with patch.dict(os.environ, {'HOME': tmpdir}):
                    res = k0s.scale(gcp_cfg, str(K0S_DIR), 'gk0s', {'ctlplanes': 3})
                self.assertEqual(res['result'], 'failure')
                self.assertIn('cloud_lb', res['reason'])
                gcp_cfg.plan.assert_not_called()

            with patch.dict(os.environ, {'HOME': tmpdir}):
                self.assertEqual(k0s.scale(gcp_cfg, str(K0S_DIR), 'gk0s', {'ctlplanes': 1, 'workers': 2})['result'],
                                 'success')

            # Detects LB for GCP (dash) and Azure (dot) when cloud_lb is omitted, and disables token reuse
            for provider, lb_name in [('gcp', 'api-gk0s'), ('azure', 'api.gk0s')]:
                _write_params(tmpdir, 'gk0s', {'cluster': 'gk0s', 'kubetype': 'k0s', 'first_ip': '10.0.0.2'})
                pcfg = _mock_config(provider=provider)
                pcfg.list_loadbalancers.return_value = [[lb_name, '34.1.2.3']]
                with patch.dict(os.environ, {'HOME': tmpdir}), \
                     patch.object(k0s, '_ensure_join_token', return_value=True) as mock_token:
                    res = k0s.scale(pcfg, str(K0S_DIR), 'gk0s', {'ctlplanes': 5})
                self.assertEqual(res['result'], 'success')
                self.assertFalse(mock_token.call_args.kwargs['reuse'])
                self.assertTrue(pcfg.plan.call_args.kwargs['overrides']['cloud_lb'])


class TestK0sKcliIntegration(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.chdir, str(REPO_ROOT))

    def _kconfig(self, provider='kvm'):
        cfg = Kconfig.__new__(Kconfig)
        cfg.type = provider
        cfg.client = 'local'
        cfg.extraclients = {}
        cfg.confpools = {}
        cfg.k = MagicMock()
        cfg.k.localkube = False
        cfg.k.info.return_value = {'ip': '10.0.0.5', 'status': 'up'}
        cfg.k.list.return_value = []
        cfg.list_loadbalancers = MagicMock(return_value=[])
        cfg.vmrules = []
        cfg.vmrules_strict = False
        cfg.plan = MagicMock(return_value={'result': 'success', 'newvms': [], 'existingvms': ['uk0s-ctlplane-0']})
        return cfg

    def test_info_kube_k0s_reads_defaults(self):
        base = Kbaseconfig.__new__(Kbaseconfig)
        out = io.StringIO()
        with patch('sys.stdout', out):
            base.info_kube_k0s(quiet=True, web=False)
        output = out.getvalue()
        self.assertIn('cluster: myk0s', output)
        self.assertIn('sdn: kuberouter', output)
        self.assertIn('enable_worker: False', output)

    def test_kconfig_dispatch_create_scale_list_delete(self):
        cfg = self._kconfig()
        self.assertEqual(cfg.create_kube('myk0s', 'k0s', overrides={'domain': 'local'})['result'], 'failure')

        real_code = k0s.create.__code__
        with patch.object(k0s, 'create', return_value={'result': 'success'}) as mock_create:
            mock_create.__code__ = real_code
            self.assertEqual(cfg.create_kube(None, 'k0s', overrides={})['result'], 'success')
            self.assertEqual(mock_create.call_args.args[2], 'myk0s')
            self.assertTrue(mock_create.call_args.args[1].endswith('/kvirt/cluster/k0s'))

        with patch.object(k0s, 'scale', return_value={'result': 'success'}) as mock_scale:
            self.assertEqual(cfg.scale_kube('myk0s', 'k0s', overrides={'workers': 2})['result'], 'success')
            self.assertEqual(mock_scale.call_args.args[2], 'myk0s')

        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = _write_params(tmpdir, 'myk0s', {'cluster': 'myk0s', 'kubetype': 'k0s', 'plan': 'myk0s',
                                                   'ctlplanes': 1, 'workers': 0, 'client': 'local'})
            cfg.k.list.return_value = [
                {'name': 'myk0s-ctlplane-0', 'kube': 'myk0s', 'kubetype': 'k0s', 'plan': 'myk0s'}
            ]
            with patch.dict(os.environ, {'HOME': tmpdir}):
                kubes = cfg.list_kubes()
                self.assertEqual(kubes['myk0s']['type'], 'k0s')
                self.assertEqual(cfg.delete_kube(None, overrides={'kubetype': 'k0s'})['result'], 'success')
                cfg.k.delete.assert_called_once_with('myk0s-ctlplane-0', snapshots=True)
                self.assertFalse(os.path.exists(cdir))

    def test_update_kube_tokens_version_and_cloud_lb(self):
        with patch('kvirt.config.which'), patch('kvirt.config.call'), patch('os.popen'):
            with tempfile.TemporaryDirectory() as tmpdir:
                # Ensures tokens, normalizes version, and uses stored cluster name when plan differs
                cdir = _write_params(tmpdir, 'uk0s', {'cluster': 'uk0s', 'kubetype': 'k0s', 'plan': 'myplan',
                                                      'ctlplanes': 1, 'workers': 0, 'token_expiry': '12h'},
                                     tokens=False)
                cfg = self._kconfig()
                with patch.dict(os.environ, {'HOME': tmpdir}), \
                     patch.object(k0s, '_ensure_join_token', return_value=True) as mock_token:
                    cfg.update_kube('uk0s', 'k0s', overrides={'workers': 2, 'version': '1.30.2+k0s.0'})
                self.assertEqual(cfg.plan.call_args.args[0], 'myplan')
                self.assertTrue(cfg.plan.call_args.kwargs['update'])
                mock_token.assert_called_once_with(cfg, 'uk0s', 'workers', cdir, ctlplanes=1,
                                                   token_expiry='12h', reuse=True)
                self.assertEqual(cfg.plan.call_args.kwargs['overrides']['version'], 'v1.30.2+k0s.0')
                with open(os.path.join(cdir, 'kcli_parameters.yml')) as f:
                    self.assertEqual(yaml.safe_load(f)['version'], 'v1.30.2+k0s.0')

                # Fails cleanly without mutating kcli_parameters.yml when token creation fails
                cdir2 = _write_params(tmpdir, 'uk0s', {'cluster': 'uk0s', 'kubetype': 'k0s', 'plan': 'uk0s',
                                                       'ctlplanes': 1, 'workers': 0}, tokens=False)
                cfg2 = self._kconfig()
                with patch.dict(os.environ, {'HOME': tmpdir}), \
                     patch.object(k0s, '_ensure_join_token', return_value=False), \
                     patch('kvirt.config.error') as mock_error:
                    with self.assertRaises(SystemExit):
                        cfg2.update_kube('uk0s', 'k0s', overrides={'workers': 2})
                self.assertIn('join token', mock_error.call_args.args[0])
                cfg2.plan.assert_not_called()
                with open(os.path.join(cdir2, 'kcli_parameters.yml')) as f:
                    self.assertEqual(yaml.safe_load(f)['workers'], 0)

                # Legacy cloud HA params without stored cloud_lb succeed with reuse=False
                _write_params(tmpdir, 'uk0s', {'cluster': 'uk0s', 'kubetype': 'k0s', 'plan': 'uk0s',
                                               'ctlplanes': 3, 'workers': 1})
                gcp_cfg = self._kconfig(provider='gcp')
                gcp_cfg.list_loadbalancers.return_value = [['api-uk0s', '34.1.2.3']]
                with patch.dict(os.environ, {'HOME': tmpdir}), \
                     patch.object(k0s, '_ensure_join_token', return_value=True) as mock_token:
                    gcp_cfg.update_kube('uk0s', 'k0s', overrides={'ctlplanes': 3, 'workers': 2})
                self.assertFalse(mock_token.call_args.kwargs['reuse'])
                self.assertTrue(gcp_cfg.plan.call_args.kwargs['overrides']['cloud_lb'])

                # Refuses ctlplane scale on cloud without LB before writing kcli_parameters.yml
                cdir3 = _write_params(tmpdir, 'uk0s', {'cluster': 'uk0s', 'kubetype': 'k0s', 'plan': 'uk0s',
                                                       'ctlplanes': 1, 'workers': 0, 'cloud_lb': False})
                gcp_nolb = self._kconfig(provider='gcp')
                with patch.dict(os.environ, {'HOME': tmpdir}), patch('kvirt.config.error') as mock_error:
                    with self.assertRaises(SystemExit):
                        gcp_nolb.update_kube('uk0s', 'k0s', overrides={'ctlplanes': 3})
                self.assertIn('cloud_lb', mock_error.call_args.args[0])
                gcp_nolb.plan.assert_not_called()
                with open(os.path.join(cdir3, 'kcli_parameters.yml')) as f:
                    self.assertEqual(yaml.safe_load(f)['ctlplanes'], 1)

    def test_partial_update_and_failed_scale_preserve_cluster(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'HOME': tmpdir}):
            params = {'cluster': 'demo', 'plan': 'shared', 'ctlplanes': 1, 'workers': 2, 'domain': 'test.org'}
            directory = _write_params(tmpdir, 'demo', params)
            cfg = self._kconfig()
            cfg.k.list.return_value = [{'name': 'unrelated', 'plan': 'shared'}]
            cfg.update_kube('demo', 'k0s', overrides={'memory': 4096})
            self.assertEqual(cfg.plan.call_count, 2)
            worker = cfg.plan.call_args.kwargs
            self.assertTrue(worker['inputfile'].endswith('/workers.yml'))
            self.assertEqual(worker['overrides']['workers'], 2)
            self.assertEqual(worker['overrides']['cluster'], 'demo')
            self.assertEqual(worker['overrides']['domain'], 'test.org')
            saved = Path(directory, 'kcli_parameters.yml')
            original = saved.read_text()
            cfg.plan.return_value = {'result': 'failure', 'reason': 'VM creation failed'}
            with self.assertRaises(SystemExit), patch('kvirt.config.error'):
                cfg.update_kube('demo', 'k0s', overrides={'workers': 3})
            cfg.k.delete.assert_not_called()
            self.assertEqual(saved.read_text(), original)
            with patch.object(k0s, '_ensure_join_token', return_value=False):
                result = cfg.scale_kube('demo', 'k0s', overrides={'workers': 3})
            self.assertEqual(result['result'], 'failure')
            self.assertEqual(saved.read_text(), original)

    def test_cli_web_gcp_manifest_wiring(self):
        from kvirt import examples
        self.assertTrue(hasattr(examples, 'kubek0screate'))
        self.assertTrue(hasattr(examples, 'kubek0sscale'))
        cli_tree = ast.parse((REPO_ROOT / 'kvirt/cli.py').read_text())
        cli_funcs = {node.name for node in cli_tree.body if isinstance(node, ast.FunctionDef)}
        for expected in ('create_k0s_kube', 'info_k0s_kube', 'scale_k0s_kube', 'update_k0s_kube'):
            self.assertIn(expected, cli_funcs)
        self.assertIn('recursive-include kvirt/cluster/k0s *', (REPO_ROOT / 'MANIFEST.in').read_text())
        self.assertIn('/kubecreateform/k0s', (REPO_ROOT / 'kvirt/web/templates/navbar.html').read_text())
        self.assertIn('k0s', (REPO_ROOT / 'kvirt/web/swagger.yml').read_text())
        self.assertIn('"k0s"', (REPO_ROOT / 'kvirt/providers/gcp/__init__.py').read_text())


@unittest.skipUnless(importlib.util.find_spec('boto3'), 'boto3 not installed')
class TestK0sAwsSecurityGroup(unittest.TestCase):
    class _Stop(Exception):
        pass

    def _aws_create(self, kubetype):
        from kvirt.providers.aws import Kaws
        k = Kaws.__new__(Kaws)
        k.keypair = 'mykey'
        k.access_key_id = 'xxx'
        k.zone = None
        k.region = 'us-east-1'
        k.exists = MagicMock(return_value=False)
        k.get_security_group_id = MagicMock(return_value=None)
        subnet = {'id': 'subnet-1', 'cidr': '10.0.0.0/24', 'private': False}
        k.list_subnets = MagicMock(return_value={'sub': subnet})
        conn = MagicMock()
        conn.describe_images.return_value = {'Images': [{'ImageId': 'ami-1', 'Name': 'ami-1',
                                                         'RootDeviceName': '/dev/sda1',
                                                         'BlockDeviceMappings': [{'Ebs': {'VolumeSize': 10}}]}]}
        conn.describe_key_pairs.return_value = {'KeyPairs': [{'KeyName': 'mykey'}]}
        conn.describe_vpcs.return_value = {'Vpcs': [{'VpcId': 'vpc-1', 'IsDefault': True}]}
        conn.describe_subnets.return_value = {'Subnets': [{'SubnetId': 'subnet-1', 'VpcId': 'vpc-1',
                                                           'DefaultForAz': True, 'AvailabilityZone': 'us-east-1a',
                                                           'Tags': []}]}
        conn.run_instances.side_effect = self._Stop
        k.conn = conn
        sg = MagicMock()
        sg.id = 'sg-kube'
        k.resource = MagicMock()
        k.resource.create_security_group.return_value = sg
        metadata = {'kube': 'myk0s', 'kubetype': kubetype, 'plan': 'myk0s'}
        try:
            k.create('myk0s-ctlplane-0', image='ami-1', flavor='t2.medium', cloudinit=False, metadata=metadata)
        except self._Stop:
            pass
        return k, sg

    def test_k0s_gets_kube_sg_with_self_rule(self):
        k, sg = self._aws_create('k0s')
        k.resource.create_security_group.assert_called_once_with(GroupName='myk0s', Description='myk0s',
                                                                 VpcId='vpc-1')
        ports = [c.kwargs.get('FromPort') for c in sg.authorize_ingress.call_args_list]
        self.assertIn(6443, ports)
        self.assertNotIn(2379, ports)
        self.assertNotIn(2380, ports)
        self_rule = {'IpProtocol': '-1', 'UserIdGroupPairs': [{'GroupId': 'sg-kube'}]}
        sg.authorize_ingress.assert_any_call(GroupId='sg-kube', IpPermissions=[self_rule])
        groups = k.conn.run_instances.call_args.kwargs['NetworkInterfaces'][0]['Groups']
        self.assertEqual(groups, ['sg-kube'])

    def test_ctlplane_added_to_lb_keeps_its_security_groups(self):
        from kvirt.providers.aws import Kaws
        k = Kaws.__new__(Kaws)
        k.conn, k.elb = MagicMock(), MagicMock()
        k.get_security_group_id = MagicMock(return_value='sg-lb')
        k.get_id = MagicMock(return_value='i-1')
        k.get_nic_id = MagicMock(return_value='eni-1')
        groups = {'myk0s-ctlplane-3': [{'GroupName': 'myk0s', 'GroupId': 'sg-kube'}]}
        k.get_security_groups = MagicMock(side_effect=lambda name: groups.get(name, []))
        k.add_vm_to_loadbalancer('myk0s-ctlplane-3', 'api.myk0s', 'vpc-1')
        k.conn.modify_network_interface_attribute.assert_called_once_with(NetworkInterfaceId='eni-1',
                                                                          Groups=['sg-kube', 'sg-lb'])

    def test_generic_has_no_self_rule(self):
        k, sg = self._aws_create('generic')
        k.resource.create_security_group.assert_called_once()
        self.assertFalse([c for c in sg.authorize_ingress.call_args_list if 'IpPermissions' in c.kwargs])


if __name__ == '__main__':
    unittest.main()
