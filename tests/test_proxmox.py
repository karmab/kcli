import shlex
from unittest.mock import Mock, patch

from kvirt.providers.proxmox import Kproxmox

DOWNLOADPATH = "/var/lib/vz/images/0"
NODE_IP = "192.0.2.10"
HOSTILE = "x;touch${IFS}pwned;.qcow2"
URL = f"https://example.com/{HOSTILE}"
HOSTILE_XZ = "y;touch${IFS}pwned;.qcow2.xz"
URL_XZ = f"https://example.com/{HOSTILE_XZ}"
STEM_XZ = "y;touch${IFS}pwned;.qcow2"
UNCOMPRESS = "unxz -f"


def make_provider():
    provider = object.__new__(Kproxmox)
    provider.imagepool = None
    provider.node = "pve1"
    provider.debug = False
    provider.conn = Mock()
    provider.conn.cluster.nextid.get.return_value = 100
    return provider


def run_add_image(url, node_ip=NODE_IP):
    provider = make_provider()
    with patch.object(provider, "_get_template_info", side_effect=[None, {"vmid": 100}]), \
            patch.object(provider, "_check_node", return_value={"name": "pve1", "ip": node_ip}), \
            patch.object(provider, "_check_storage", return_value={"storage": "local"}), \
            patch.object(provider, "_wait_for", return_value=(True, None)), \
            patch("kvirt.providers.proxmox.call", return_value=0) as call:
        result = provider.add_image(url, "local", name="template")
    assert result == {"result": "success"}
    return [c.args[0] for c in call.call_args_list]


def shell_words(command):
    """Split like the shell, keeping unquoted ; & | as their own tokens."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    return list(lexer)


class TestAddImageCommandQuoting:
    def test_hostile_basename_stays_one_token(self):
        download, remove = run_add_image(URL)

        # The remote command must reach ssh as one literal local argument, so the
        # local shell cannot expand $ or backticks inside it.
        for command in (download, remove):
            argv = shlex.split(command)
            assert argv[:2] == ["ssh", f"root@{NODE_IP}"]
            assert len(argv) == 3

        # The remote shell must see the hostile basename as one quoted token.
        assert shlex.split(download)[2] == (
            f"mkdir -p {DOWNLOADPATH} && "
            f"curl -L {shlex.quote(URL)} -o {DOWNLOADPATH}/{shlex.quote(HOSTILE)}"
        )
        assert shlex.split(remove)[2] == f"rm {DOWNLOADPATH}/{shlex.quote(HOSTILE)}"

    def test_compressed_basename_is_quoted_and_stemmed(self):
        download, remove = run_add_image(URL_XZ)
        remote_download = shlex.split(download)[2]

        # The archive name is quoted in both the download and the uncompress step.
        assert f"-o {DOWNLOADPATH}/{shlex.quote(HOSTILE_XZ)}" in remote_download
        assert f"{UNCOMPRESS} {DOWNLOADPATH}/{shlex.quote(HOSTILE_XZ)}" in remote_download
        # Cleanup targets the uncompressed stem, still quoted.
        assert shlex.split(remove)[2] == f"rm {DOWNLOADPATH}/{shlex.quote(STEM_XZ)}"

    def test_node_ip_stays_one_local_token(self):
        download, remove = run_add_image(URL, node_ip=f"{NODE_IP};id")

        for command in (download, remove):
            argv = shell_words(command)
            assert argv[1] == f"root@{NODE_IP};id"
            assert len(argv) == 3
