import pytest
import yaml

from kvirt.common import cloudinit, process_files


@pytest.mark.parametrize('content', [
    'plain\n  indented\n',
    '  indented first line\nplain\n',
    '\n\n    indented after empty lines\nplain\n',
])
def test_process_files_keeps_content(tmp_path, content):
    origin = tmp_path / 'my.conf'
    origin.write_text(content)
    files = [{'path': '/etc/inline.conf', 'content': content}, {'path': '/etc/my.conf', 'origin': str(origin)}]
    entries = yaml.safe_load(process_files(files=files))
    assert [entry['path'] for entry in entries] == ['/etc/inline.conf', '/etc/my.conf']
    for entry in entries:
        assert entry['content'].rstrip('\n') == content.rstrip('\n')


def test_cloudinit_with_indented_file(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    files = [{'path': '/etc/my.conf', 'content': '  option one\nend\n'}]
    userdata = cloudinit('vm1', keys=['ssh-ed25519 AAAA me'], files=files)[0]
    data = yaml.safe_load(userdata)
    assert data['ssh_authorized_keys'] == ['ssh-ed25519 AAAA me']
    assert data['write_files'][0]['content'].splitlines() == ['  option one', 'end']
