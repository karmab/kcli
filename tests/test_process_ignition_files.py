from base64 import b64decode

from kvirt.common import process_ignition_files

CONTENT = '#!/bin/bash\ncat <<EOF > /etc/motd\nhello {{ name }}\nEOF\n'


def decode(filesdata):
    return b64decode(filesdata[0]['contents']['source'].split('base64,')[1]).decode()


def test_unrendered_file_is_not_changed(tmp_path):
    origin = tmp_path / 'motd.sh'
    origin.write_text(CONTENT)
    files = [{'path': '/usr/local/bin/motd.sh', 'origin': str(origin), 'render': False}]
    filesdata, _, _ = process_ignition_files(files=files, overrides={'name': 'vm1'})
    assert decode(filesdata) == CONTENT


def test_unrendered_unit_is_not_changed(tmp_path):
    origin = tmp_path / 'my.service'
    unit = '[Service]\nExecStart=/bin/sh -c "echo \\\n  hello"\n'
    origin.write_text(unit)
    files = [{'path': '/etc/systemd/system/my.service', 'origin': str(origin), 'render': False}]
    _, unitsdata, _ = process_ignition_files(files=files, overrides={'name': 'vm1'})
    assert unitsdata[0]['contents'] == unit
