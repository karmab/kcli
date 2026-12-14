import ast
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


K0S_DIR = Path(__file__).resolve().parents[1] / 'kvirt/cluster/k0s'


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
        'ubuntu': False,
    })
    data.update(overrides)
    return data


class TestK0sTemplates(unittest.TestCase):
    def setUp(self):
        self.env = _make_env()

    def _assert_valid_bash(self, script_text, label):
        result = subprocess.run(['bash', '-n'], input=script_text, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, f"bash -n failed for {label}: {result.stderr}")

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

        bootstrap_sh = self.env.get_template('bootstrap.sh').render(**ctx)
        self._assert_valid_bash(bootstrap_sh, 'single-node bootstrap.sh')
        self.assertIn('k0s install controller -c /etc/k0s/k0s.yaml --enable-worker --no-taints', bootstrap_sh)
        self.assertNotIn('externalAddress:', bootstrap_sh)
        self.assertIn('provider: kuberouter', bootstrap_sh)
        self.assertIn('test -s /root/controller-token && test -s /root/worker-token', bootstrap_sh)
        self.assertNotIn('| head -1', bootstrap_sh)
        self.assertNotIn('grep -v secondary', bootstrap_sh)

        deploy_sh = self.env.get_template('deploy.sh').render(**ctx)
        self._assert_valid_bash(deploy_sh, 'single-node deploy.sh')
        self.assertNotIn('keepalived.sh', deploy_sh)
        self.assertIn('bash /root/bootstrap.sh', deploy_sh)

    def test_ha_onprem_templates_and_scripts(self):
        ctx = _base_vars(ctlplanes=3, workers=2, api_ip='192.168.122.250', virtual_router_id=42, sdn='calico',
                         extra_ctlplane_args=['--debug'], extra_worker_args=['--kubelet-extra-args=--max-pods=110'])
        bootstrap_yml = yaml.safe_load(self.env.get_template('bootstrap.yml').render(**ctx))
        vm0 = bootstrap_yml['myk0s-ctlplane-0']
        self.assertIn('keepalived.conf', vm0['files'])
        self.assertIn('keepalived.sh', vm0['files'])

        bootstrap_sh = self.env.get_template('bootstrap.sh').render(**ctx)
        self._assert_valid_bash(bootstrap_sh, 'ha bootstrap.sh')
        self.assertIn('externalAddress: ${API_IP}', bootstrap_sh)
        self.assertIn('provider: calico', bootstrap_sh)
        self.assertIn('--debug', bootstrap_sh)
        self.assertNotIn('--enable-worker', bootstrap_sh)

        ctlplanes_yml = yaml.safe_load(self.env.get_template('ctlplanes.yml').render(**ctx))
        self.assertEqual(set(ctlplanes_yml.keys()), {'myk0s-ctlplane-1', 'myk0s-ctlplane-2'})
        token_entries = [f for f in ctlplanes_yml['myk0s-ctlplane-1']['files'] if isinstance(f, dict)]
        self.assertEqual(token_entries[0]['path'], '/root/token')
        self.assertTrue(token_entries[0]['origin'].endswith('/auth/controller-token'))
        self.assertFalse(token_entries[0]['render'])

        workers_yml = yaml.safe_load(self.env.get_template('workers.yml').render(**ctx))
        self.assertEqual(set(workers_yml.keys()), {'myk0s-worker-0', 'myk0s-worker-1'})
        wtoken_entries = [f for f in workers_yml['myk0s-worker-0']['files'] if isinstance(f, dict)]
        self.assertEqual(wtoken_entries[0]['path'], '/root/token')
        self.assertTrue(wtoken_entries[0]['origin'].endswith('/auth/worker-token'))
        self.assertFalse(wtoken_entries[0]['render'])

        ctl_join = self.env.get_template('join.sh').render(**_base_vars(
            name='myk0s-ctlplane-1', ctlplanes=3, workers=2, api_ip='192.168.122.250', sdn='calico',
            extra_ctlplane_args=['--debug']
        ))
        self._assert_valid_bash(ctl_join, 'ha ctlplane join.sh')
        self.assertIn('k0s install controller -c /etc/k0s/k0s.yaml --token-file /root/token --debug', ctl_join)
        self.assertNotIn('--enable-worker', ctl_join)

        wrk_join = self.env.get_template('join.sh').render(**_base_vars(
            name='myk0s-worker-0', ctlplanes=3, workers=2, api_ip='192.168.122.250', sdn='calico',
            extra_worker_args=['--kubelet-extra-args=--max-pods=110']
        ))
        self._assert_valid_bash(wrk_join, 'ha worker join.sh')
        self.assertIn('k0s install worker --token-file /root/token --kubelet-extra-args=--max-pods=110', wrk_join)

        keepalived_conf = self.env.get_template('keepalived.conf').render(**ctx)
        self.assertIn('https://0:6443/readyz', keepalived_conf)
        self.assertIn('priority 102', keepalived_conf)
        self.assertIn('virtual_router_id 42', keepalived_conf)
        self.assertIn('192.168.122.250/NETMASK', keepalived_conf)

        keepalived_conf_1 = self.env.get_template('keepalived.conf').render(**_base_vars(
            name='myk0s-ctlplane-1', api_ip='192.168.122.250', virtual_router_id=42
        ))
        self.assertIn('priority 101', keepalived_conf_1)

        keepalived_sh = self.env.get_template('keepalived.sh').render(**ctx)
        self._assert_valid_bash(keepalived_sh, 'keepalived.sh')
        self.assertNotIn('| head -1', keepalived_sh)

    def test_cloud_lb_sslip_manifests_and_sdn_variants(self):
        env_manifests = _make_env(has_manifests=True)
        ctx = _base_vars(config_type='aws', ctlplanes=3, workers=2, cloud_lb=True,
                         api_ip='api.myk0s.karmalabs.corp', sdn='cilium', version='v1.32.2+k0s.0',
                         enable_worker=True, no_taints=False)
        cloud_lb = yaml.safe_load(self.env.get_template('cloud_lb_api.yml').render(**ctx))
        lb = cloud_lb['api.myk0s']
        self.assertEqual(lb['ports'], [6443, 8132, 8133, 9443])
        self.assertEqual(lb['vms'], ['myk0s-ctlplane-0', 'myk0s-ctlplane-1', 'myk0s-ctlplane-2'])

        bootstrap_sh = self.env.get_template('bootstrap.sh').render(**ctx)
        self._assert_valid_bash(bootstrap_sh, 'cloud cilium bootstrap.sh')
        self.assertIn('K0S_VERSION=v1.32.2+k0s.0 sh', bootstrap_sh)
        self.assertIn('provider: custom', bootstrap_sh)
        self.assertIn('cilium install', bootstrap_sh)
        self.assertIn('--enable-worker', bootstrap_sh)
        self.assertNotIn('--no-taints', bootstrap_sh)

        # Single-node cloud_lb=True uses api.<cluster>.<domain>
        cloud_single_sh = self.env.get_template('bootstrap.sh').render(**_base_vars(
            config_type='aws', ctlplanes=1, workers=0, cloud_lb=True, api_ip='api.myk0s.karmalabs.corp'
        ))
        self._assert_valid_bash(cloud_single_sh, 'cloud single lb bootstrap.sh')
        self.assertIn('API_IP=api.myk0s.karmalabs.corp', cloud_single_sh)

        # sslip includes both sslip DNS and raw api_ip in SANs
        sslip_ctx = _base_vars(ctlplanes=3, workers=0, api_ip='192.168.122.250', sslip=True)
        sslip_sh = self.env.get_template('bootstrap.sh').render(**sslip_ctx)
        self._assert_valid_bash(sslip_sh, 'sslip bootstrap.sh')
        self.assertIn('API_IP=api.192-168-122-250.sslip.io', sslip_sh)
        self.assertIn('- 192.168.122.250', sslip_sh)

        # extra_scripts with path uses basename in deploy.sh, and manifests dir is copied
        none_ctx = _base_vars(sdn='none', ctlplanes=1, workers=0, extra_scripts=['scripts/custom.sh'])
        none_sh = self.env.get_template('bootstrap.sh').render(**none_ctx)
        self._assert_valid_bash(none_sh, 'sdn=none bootstrap.sh')
        self.assertIn('provider: custom', none_sh)
        self.assertNotIn('cilium install', none_sh)
        none_yml = yaml.safe_load(env_manifests.get_template('bootstrap.yml').render(**none_ctx))
        files = none_yml['myk0s-ctlplane-0']['files']
        self.assertIn('scripts/custom.sh', files)
        self.assertTrue(any(isinstance(f, dict) and f.get('path') == '/root/manifests' for f in files))
        none_deploy = self.env.get_template('deploy.sh').render(**none_ctx)
        self._assert_valid_bash(none_deploy, 'extra_scripts deploy.sh')
        self.assertIn('bash /root/custom.sh', none_deploy)

        # Scale recreating ctlplane-0 uses join.sh and ctlplane-1 as join target
        recreate_ctx = _base_vars(name='myk0s-ctlplane-0', scale=True, ctlplanes=3, workers=0, api_ip=None)
        recreate_deploy = self.env.get_template('deploy.sh').render(**recreate_ctx)
        self._assert_valid_bash(recreate_deploy, 'recreate ctlplane-0 deploy.sh')
        self.assertIn('bash /root/join.sh', recreate_deploy)
        recreate_join = self.env.get_template('join.sh').render(**recreate_ctx)
        self._assert_valid_bash(recreate_join, 'recreate ctlplane-0 join.sh')
        self.assertIn('echo "192.168.122.11 api.myk0s.karmalabs.corp" >> /etc/hosts', recreate_join)


class TestK0sLifecycle(unittest.TestCase):
    def _mock_config(self, provider='kvm'):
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
        cfg.k.info.return_value = {'ip': '192.168.122.10'}
        cfg.k.get_vpcid_of_vm.return_value = 'vpc-12345'
        cfg.plan.return_value = {'result': 'success', 'newvms': ['vm-1'], 'existingvms': []}
        cfg.list_loadbalancers.return_value = [['api-aws-k0s', '54.1.2.3']]
        cfg.process_inputfile.return_value = 'apiVersion: apps/v1\nkind: Deployment\n'
        return cfg

    def test_create_all_validation_errors(self):
        cfg = self._mock_config()
        with patch.object(k0s, 'get_ssh_pub_key', return_value=None):
            res = k0s.create(cfg, str(K0S_DIR), 'testk0s', {})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('public key', res['reason'])

        with patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'):
            res = k0s.create(cfg, str(K0S_DIR), 'testk0s', {'sdn': 'invalid-cni'})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('Invalid sdn', res['reason'])

            res = k0s.create(cfg, str(K0S_DIR), 'testk0s', {'ctlplanes': 0})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('Invalid number of ctlplanes', res['reason'])

            res = k0s.create(cfg, str(K0S_DIR), 'testk0s', {'ctlplanes': -1})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('Invalid number of ctlplanes', res['reason'])

            # Missing network on HA
            cfg_nonet = self._mock_config()
            cfg_nonet.k.info_network.return_value = {}
            res = k0s.create(cfg_nonet, str(K0S_DIR), 'testk0s', {'ctlplanes': 3})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('Issue getting network', res['reason'])

            # N/A CIDR on HA
            cfg_nacidr = self._mock_config()
            cfg_nacidr.k.info_network.return_value = {'type': 'routed', 'cidr': 'N/A'}
            res = k0s.create(cfg_nacidr, str(K0S_DIR), 'testk0s', {'ctlplanes': 3})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('api_ip', res['reason'])

            # Non-routed/bridge provider without api_ip on HA
            cfg_bridge = self._mock_config(provider='vsphere')
            cfg_bridge.k.info_network.return_value = {'type': 'bridged', 'cidr': 'N/A'}
            res = k0s.create(cfg_bridge, str(K0S_DIR), 'testk0s', {'ctlplanes': 3})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('define api_ip', res['reason'])

            # Existing clusterdir fails without --force
            with tempfile.TemporaryDirectory() as tmpdir:
                os.makedirs(os.path.join(tmpdir, '.kcli/clusters/existing'), exist_ok=True)
                with patch.dict(os.environ, {'HOME': tmpdir}):
                    res = k0s.create(cfg, str(K0S_DIR), 'existing', {})
                    self.assertEqual(res['result'], 'failure')
                    self.assertIn('--force', res['reason'])

        aws_cfg = self._mock_config(provider='aws')
        with patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'):
            res = k0s.create(aws_cfg, str(K0S_DIR), 'testk0s', {'ctlplanes': 3, 'cloud_lb': False})
            self.assertEqual(res['result'], 'failure')
            self.assertIn('cloud_lb', res['reason'])

    def test_create_dedicated_vs_enable_worker_and_params_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'get_new_vip', return_value=None), \
                 patch.object(k0s, '_wait_for_controllers', return_value=True) as mock_wait_ctl, \
                 patch.object(k0s, 'wait_for_nodes', return_value=True) as mock_wait, \
                 patch.object(k0s, 'call') as mock_call:
                os.makedirs(os.path.join(tmpdir, '.kcli'), exist_ok=True)
                cfg = self._mock_config()

                # Single-node: waits for 1 node, no api_ip, persists ctlplanes/workers/domain/network
                res0 = k0s.create(cfg, str(K0S_DIR), 'single-k0s', {})
                self.assertEqual(res0['result'], 'success')
                mock_wait_ctl.assert_not_called()
                mock_wait.assert_called_once_with(1)
                with open(os.path.join(tmpdir, '.kcli/clusters/single-k0s/kcli_parameters.yml')) as f:
                    p0 = yaml.safe_load(f)
                self.assertEqual(p0['ctlplanes'], 1)
                self.assertEqual(p0['workers'], 0)
                self.assertEqual(p0['domain'], 'karmalabs.corp')
                self.assertEqual(p0['network'], 'default')
                self.assertIsNone(p0['api_ip'])

                # Dedicated HA: waits for 3 etcd controllers and 2 workers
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
                self.assertEqual(params['api_ip'], '192.168.122.253')
                self.assertTrue(params['automatic_api_ip'])

                # Mixed HA (enable_worker=True): waits for all 5 nodes via kubectl
                mock_wait.reset_mock()
                mock_wait_ctl.reset_mock()
                res2 = k0s.create(cfg, str(K0S_DIR), 'ha-mixed',
                                  {'ctlplanes': 3, 'workers': 2, 'enable_worker': True})
                self.assertEqual(res2['result'], 'success')
                mock_wait_ctl.assert_not_called()
                mock_wait.assert_called_once_with(5)

    def test_create_aws_cloud_features_autoscale_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, '.kcli'), exist_ok=True)
            aws_cfg = self._mock_config(provider='aws')
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, '_wait_for_controllers', return_value=True), \
                 patch.object(k0s, 'wait_for_nodes', return_value=True), \
                 patch.object(k0s, 'update_etc_hosts') as mock_hosts, \
                 patch.object(k0s, 'deploy_cloud_storage') as mock_storage, \
                 patch.object(k0s, 'call') as mock_call:
                res = k0s.create(aws_cfg, str(K0S_DIR), 'aws-k0s',
                                 {'ctlplanes': 3, 'workers': 2, 'cloud_lb': True, 'autoscale': True,
                                  'cloud_storage': True, 'autolabel': True})
                self.assertEqual(res['result'], 'success')
                mock_hosts.assert_called_once_with('aws-k0s', 'karmalabs.corp', '54.1.2.3')
                mock_storage.assert_called_once_with(aws_cfg, 'aws-k0s')
                aws_cfg.import_in_kube.assert_called_once()
                self.assertEqual(mock_call.call_count, 2)  # autoscale + autolabel

            # wait_for_nodes timeout returns failure
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'wait_for_nodes', return_value=False):
                res_to = k0s.create(aws_cfg, str(K0S_DIR), 'aws-timeout',
                                    {'ctlplanes': 1, 'workers': 1, 'cloud_lb': False})
                self.assertEqual(res_to['result'], 'failure')
                self.assertIn('Timeout', res_to['reason'])

            # async=True returns early without waiting for nodes
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'wait_for_nodes') as mock_wait:
                res_async = k0s.create(aws_cfg, str(K0S_DIR), 'aws-async',
                                       {'ctlplanes': 1, 'workers': 0, 'async': True})
                self.assertEqual(res_async['result'], 'success')
                mock_wait.assert_not_called()

    def test_create_kubevirt_service_ports(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, '.kcli'), exist_ok=True)
            cfg = self._mock_config(provider='kubevirt')
            cfg.k.namespace = 'default'
            cfg.k.access_mode = 'LoadBalancer'
            cfg.k.create_service.return_value = '10.96.0.50'
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, 'get_ssh_pub_key', return_value='ssh-rsa AAA'), \
                 patch.object(k0s, 'which', return_value='/usr/bin/kubectl'), \
                 patch.object(k0s, 'wait_for_nodes', return_value=True), \
                 patch.object(k0s, 'call'):
                res = k0s.create(cfg, str(K0S_DIR), 'kv-k0s', {'ctlplanes': 3, 'workers': 0})
                self.assertEqual(res['result'], 'success')
                cfg.k.create_service.assert_called_once_with(
                    'kv-k0s-api', 'default', {'kcli/plan': 'kv-k0s', 'kcli/role': 'ctlplane'},
                    _type='LoadBalancer', ports=[6443, 8132, 8133, 9443]
                )

    def test_scale_reuses_regenerates_and_handles_vmrules_and_missing_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            authdir = os.path.join(tmpdir, '.kcli/clusters/myk0s/auth')
            os.makedirs(authdir, exist_ok=True)
            with open(os.path.join(tmpdir, '.kcli/clusters/myk0s/kcli_parameters.yml'), 'w') as f:
                yaml.safe_dump({
                    'cluster': 'myk0s', 'kubetype': 'k0s', 'ctlplanes': 1, 'workers': 1,
                    'first_ip': '192.168.122.10', 'api_ip': None, 'image': 'centos9stream'
                }, f)
            controller_token = os.path.join(authdir, 'controller-token')
            with open(controller_token, 'w') as f:
                f.write('existing-controller-token\n')
            worker_token = os.path.join(authdir, 'worker-token')
            with open(worker_token, 'w') as f:
                f.write('existing-worker-token\n')

            cfg = self._mock_config()
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, '_ssh_credentials', return_value=('root', '192.168.122.10', None)) as mock_ssh_creds:
                res = k0s.scale(cfg, str(K0S_DIR), 'myk0s', {'workers': 3})
                self.assertEqual(res['result'], 'success')
                mock_ssh_creds.assert_not_called()

            # Missing token regenerated via SSH, skipping down ctlplane-0 and failing ctlplane-1 -> ctlplane-2
            os.remove(worker_token)
            cfg.k.info.side_effect = lambda name: (
                {'ip': '192.168.122.10', 'status': 'down'} if name.endswith('-0')
                else {'ip': '192.168.122.11', 'status': 'up'} if name.endswith('-1')
                else {'ip': '192.168.122.12', 'status': 'up'}
            )
            empty_then_token = [MagicMock(), MagicMock()]
            empty_then_token[0].read.return_value = ''
            empty_then_token[1].read.return_value = 'fresh-worker-token\n'
            cred_effects = [('root', '192.168.122.11', None), ('root', '192.168.122.12', None)]
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, '_ssh_credentials', side_effect=cred_effects) as mock_creds, \
                 patch.object(k0s, 'ssh', return_value='ssh root@ctl k0s token create'), \
                 patch('os.popen', side_effect=empty_then_token):
                res = k0s.scale(cfg, str(K0S_DIR), 'myk0s', {'ctlplanes': 3, 'workers': 4})
                self.assertEqual(res['result'], 'success')
                self.assertEqual(mock_creds.call_args_list[-1].args, (cfg.k, 'myk0s-ctlplane-2'))
                with open(worker_token) as f:
                    self.assertEqual(f.read().strip(), 'fresh-worker-token')
            cfg.k.info.side_effect = None
            cfg.k.info.return_value = {'ip': '192.168.122.10', 'status': 'up'}

            # Failure when token cannot be regenerated
            os.remove(worker_token)
            empty_pipe = MagicMock()
            empty_pipe.read.return_value = ''
            with patch.dict(os.environ, {'HOME': tmpdir}), \
                 patch.object(k0s, '_ssh_credentials', return_value=('root', '192.168.122.10', None)), \
                 patch.object(k0s, 'ssh', return_value='ssh ...'), \
                 patch('os.popen', return_value=empty_pipe):
                res_fail = k0s.scale(cfg, str(K0S_DIR), 'myk0s', {'workers': 5})
                self.assertEqual(res_fail['result'], 'failure')
                self.assertIn('join token', res_fail['reason'])

            # vmrules_strict adjusts worker count and passes vmrules_names
            with open(worker_token, 'w') as f:
                f.write('existing-worker-token\n')
            cfg.vmrules = [{'myk0s-worker-0': {}}, {'myk0s-worker-1': {}}]
            cfg.vmrules_strict = True
            cfg.plan.reset_mock()
            with patch.dict(os.environ, {'HOME': tmpdir}):
                res_rules = k0s.scale(cfg, str(K0S_DIR), 'myk0s', {'workers': 5})
                self.assertEqual(res_rules['result'], 'success')
                passed_overrides = cfg.plan.call_args.kwargs['overrides']
                self.assertEqual(passed_overrides['workers'], 2)
                self.assertEqual(passed_overrides['vmrules_names'], ['myk0s-worker-0', 'myk0s-worker-1'])


class TestK0sKcliIntegration(unittest.TestCase):
    def test_info_kube_k0s_reads_defaults(self):
        base = Kbaseconfig.__new__(Kbaseconfig)
        params = base.info_kube_k0s(quiet=True, web=True)
        self.assertIsNone(params)  # info_kube_k0s does not return, but info_plan(..., web=True) does
        out = io.StringIO()
        with patch('sys.stdout', out):
            base.info_kube_k0s(quiet=True, web=False)
        output = out.getvalue()
        self.assertIn('cluster: myk0s', output)
        self.assertIn('sdn: kuberouter', output)
        self.assertIn('enable_worker: False', output)

    def test_kconfig_dispatch_create_scale_update_delete_list(self):
        cfg = Kconfig.__new__(Kconfig)
        cfg.type = 'kvm'
        cfg.client = 'local'
        cfg.extraclients = {}
        cfg.confpools = {}
        cfg.k = MagicMock()
        cfg.k.localkube = False

        # Domain .local rejected by Kconfig.create_kube
        res_local = cfg.create_kube('myk0s', 'k0s', overrides={'domain': 'local'})
        self.assertEqual(res_local['result'], 'failure')

        # create_kube dispatches to k0s.create with default cluster name myk0s
        real_code = k0s.create.__code__
        with patch.object(k0s, 'create', return_value={'result': 'success'}) as mock_create:
            mock_create.__code__ = real_code
            res = cfg.create_kube(None, 'k0s', overrides={})
            self.assertEqual(res['result'], 'success')
            self.assertEqual(mock_create.call_args.args[2], 'myk0s')
            self.assertTrue(mock_create.call_args.args[1].endswith('/kvirt/cluster/k0s'))

        # scale_kube dispatches to k0s.scale
        with patch.object(k0s, 'scale', return_value={'result': 'success'}) as mock_scale:
            res = cfg.scale_kube('myk0s', 'k0s', overrides={'workers': 2})
            self.assertEqual(res['result'], 'success')
            self.assertEqual(mock_scale.call_args.args[2], 'myk0s')
            self.assertTrue(mock_scale.call_args.args[1].endswith('/kvirt/cluster/k0s'))

        # list_kubes picks up k0s VMs and clusterdir
        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = os.path.join(tmpdir, '.kcli/clusters/myk0s')
            os.makedirs(cdir, exist_ok=True)
            with open(os.path.join(cdir, 'kcli_parameters.yml'), 'w') as f:
                yaml.safe_dump({'cluster': 'myk0s', 'kubetype': 'k0s', 'plan': 'myk0s',
                                'ctlplanes': 1, 'workers': 0, 'client': 'local'}, f)
            cfg.k.list.return_value = [
                {'name': 'myk0s-ctlplane-0', 'kube': 'myk0s', 'kubetype': 'k0s', 'plan': 'myk0s'}
            ]
            with patch.dict(os.environ, {'HOME': tmpdir}):
                kubes = cfg.list_kubes()
                self.assertIn('myk0s', kubes)
                self.assertEqual(kubes['myk0s']['type'], 'k0s')

                # update_kube runs ctlplanes role cleanly without KeyError
                cfg.plan = MagicMock(return_value={'newvms': [], 'existingvms': ['myk0s-ctlplane-0']})
                cfg.update_kube('myk0s', 'k0s', overrides={'ctlplanes': 1, 'workers': 0})
                cfg.plan.assert_called_once()
                self.assertTrue(cfg.plan.call_args.kwargs['inputfile'].endswith('/k0s/ctlplanes.yml'))

                # delete_kube cleans up VMs and clusterdir using default myk0s
                res_del = cfg.delete_kube(None, overrides={'kubetype': 'k0s'})
                self.assertEqual(res_del['result'], 'success')
                cfg.k.delete.assert_called_once_with('myk0s-ctlplane-0', snapshots=True)
                self.assertFalse(os.path.exists(cdir))

    def test_cli_web_gcp_manifest_wiring(self):
        from kvirt import examples
        self.assertTrue(hasattr(examples, 'kubek0screate'))
        self.assertTrue(hasattr(examples, 'kubek0sscale'))
        repo_root = K0S_DIR.parents[2]
        cli_tree = ast.parse((repo_root / 'kvirt/cli.py').read_text())
        cli_funcs = {node.name for node in cli_tree.body if isinstance(node, ast.FunctionDef)}
        for expected in ('create_k0s_kube', 'info_k0s_kube', 'scale_k0s_kube', 'update_k0s_kube'):
            self.assertIn(expected, cli_funcs)
        self.assertIn('recursive-include kvirt/cluster/k0s *', (repo_root / 'MANIFEST.in').read_text())
        self.assertIn('/kubecreateform/k0s', (repo_root / 'kvirt/web/templates/navbar.html').read_text())
        self.assertIn('k0s', (repo_root / 'kvirt/web/swagger.yml').read_text())
        self.assertIn('"k0s"', (repo_root / 'kvirt/providers/gcp/__init__.py').read_text())


if __name__ == '__main__':
    unittest.main()
