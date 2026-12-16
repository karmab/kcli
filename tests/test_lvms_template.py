import unittest
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from kvirt.jinjafilters.jinjafilters import jinjafilters


class TestLVMSTemplate(unittest.TestCase):
    def setUp(self):
        directory = Path(__file__).resolve().parents[1] / 'kvirt/cluster/openshift/apps/lvms-operator'
        environment = Environment(loader=FileSystemLoader(str(directory)), undefined=StrictUndefined,
                                  trim_blocks=True, lstrip_blocks=True)
        environment.filters.update(jinjafilters)
        self.template = environment.get_template('cr.yml')
        self.parameters = yaml.safe_load((directory / 'kcli_default.yml').read_text())
        self.parameters['namespace'] = 'openshift-lvm-storage'

    def render_device_class(self):
        return yaml.safe_load(self.template.render(self.parameters))['spec']['storage']['deviceClasses'][0]

    def test_default_has_no_node_selector(self):
        device_class = self.render_device_class()
        self.assertNotIn('nodeSelector', device_class)
        self.assertNotIn('deviceSelector', device_class)
        self.assertEqual(device_class['name'], 'vg1')

    def test_node_selector_preserves_terms_and_string_values(self):
        selector = {'nodeSelectorTerms': [
            {'matchExpressions': [
                {'key': 'kubernetes.io/hostname', 'operator': 'In',
                 'values': ['mycluster-ctlplane-1.example.com']},
                {'key': 'storage', 'operator': 'In', 'values': ['true', '01', 'null']},
                {'key': 'excluded', 'operator': 'DoesNotExist'},
            ]},
            {'matchFields': [{'key': 'metadata.name', 'operator': 'In', 'values': ['another-node']}]},
        ]}
        self.parameters.update(lvms_node_selector=selector, lvms_devices=['vdb'])
        device_class = self.render_device_class()
        self.assertEqual(device_class['nodeSelector'], selector)
        self.assertEqual(device_class['deviceSelector'], {'paths': ['/dev/vdb']})


if __name__ == '__main__':
    unittest.main()
