from ipaddress import ip_network
import json
from kvirt.common import success, pprint, warning, info2, container_mode, wait_cloud_dns, update_etc_hosts, fix_typos
from kvirt.common import get_kubectl, get_ssh_pub_key, _ssh_credentials, ssh, deploy_cloud_storage, wait_for_nodes
from kvirt.common import get_new_vip
import os
from random import choice
import re
from shutil import which
from socket import gethostbyname
from string import ascii_letters, digits
from subprocess import call
from tempfile import NamedTemporaryFile
from time import sleep
from yaml import safe_dump, safe_load

cloud_providers = ['aws', 'azure', 'gcp', 'ibm', 'hcloud']
valid_sdns = ['kuberouter', 'calico', 'cilium', 'custom', 'none']


def _normalize_version(data):
    version = data.get('version')
    if version:
        version = str(version)
        if not version.startswith('v'):
            version = f'v{version}'
        data['version'] = version
    return version


def _get_cloud_lb(config, cluster):
    # azure keeps the dots in the loadbalancer name
    for lbentry in config.list_loadbalancers():
        if lbentry[0].replace('.', '-') == f'api-{cluster}'.replace('.', '-'):
            return lbentry[1]
    return None


def _set_cloud_lb(config, cluster, data):
    if config.type not in cloud_providers:
        data['cloud_lb'] = data.get('cloud_lb', False)
        return True
    cloud_lb = data.get('cloud_lb')
    ctlplanes = data.get('ctlplanes', 1)
    lb = _get_cloud_lb(config, cluster) if cloud_lb is None or ctlplanes > 1 else None
    data['cloud_lb'] = lb is not None if cloud_lb is None else cloud_lb
    return ctlplanes == 1 or (data['cloud_lb'] and lb is not None)


def _prepare_update(config, cluster, data, clusterdir):
    _normalize_version(data)
    if data.get('ctlplanes', 1) < 1 or data.get('workers', 0) < 0:
        return {'result': 'failure', 'reason': 'Invalid number of ctlplanes or workers'}
    if not _set_cloud_lb(config, cluster, data):
        msg = "Scaling ctlplanes on cloud providers requires a cluster created with cloud_lb"
        return {'result': 'failure', 'reason': msg}
    reuse = config.type not in cloud_providers or not data['cloud_lb']
    for role in ['ctlplanes', 'workers']:
        if data.get(role, 0) <= (1 if role == 'ctlplanes' else 0):
            continue
        if not _ensure_join_token(config, cluster, role, clusterdir,
                                  ctlplanes=data.get('ctlplanes', 1),
                                  token_expiry=data.get('token_expiry', '0s'),
                                  reuse=reuse):
            return {'result': 'failure', 'reason': f"Could not obtain k0s join token for {role}"}
    return {'result': 'success'}


def _ensure_join_token(config, cluster, role, clusterdir, ctlplanes=1, token_expiry='0s', reuse=True):
    token_expiry = str(token_expiry or '0s')
    token_role = 'controller' if role == 'ctlplanes' else 'worker'
    authdir = f"{clusterdir}/auth"
    token_path = f"{authdir}/{token_role}-token"
    if token_expiry not in ['0s', '0']:
        reuse = False
    if reuse and os.path.exists(token_path) and os.path.getsize(token_path) > 0:
        return True
    os.makedirs(authdir, exist_ok=True)
    candidates = []
    fallbacks = []
    for index in range(max(int(ctlplanes), 2)):
        candidate = f"{cluster}-ctlplane-{index}"
        info = config.k.info(candidate)
        if not info:
            continue
        if str(info.get('status')).lower() in ['up', 'running']:
            candidates.append(candidate)
        elif info.get('status') != 'down':
            fallbacks.append(candidate)
    for source_vm in candidates + fallbacks:
        first_ip, first_vmport = _ssh_credentials(config.k, source_vm)[1:]
        if not first_ip:
            continue
        tokencmd = f"k0s token create --role={token_role} --expiry={token_expiry}"
        tokencmd = ssh(source_vm, ip=first_ip, user='root', tunnel=config.tunnel,
                       tunnelhost=config.tunnelhost, tunnelport=config.tunnelport, tunneluser=config.tunneluser,
                       insecure=True, cmd=tokencmd, vmport=first_vmport)
        token = os.popen(tokencmd).read().strip()
        if token:
            with open(token_path, 'w') as f:
                f.write(token + '\n')
            os.chmod(token_path, 0o600)
            return True
    return False


def _wait_for_controllers(config, cluster, ctlplanes):
    timeout = 720
    counter = 0
    first_vm = f"{cluster}-ctlplane-0"
    first_ip, first_vmport = _ssh_credentials(config.k, first_vm)[1:]
    cmd = ssh(first_vm, ip=first_ip, user='root', tunnel=config.tunnel,
              tunnelhost=config.tunnelhost, tunnelport=config.tunnelport, tunneluser=config.tunneluser,
              insecure=True, cmd="k0s etcd member-list", vmport=first_vmport)
    while True:
        output = os.popen(cmd).read().strip()
        if output:
            try:
                if len(json.loads(output).get('members', {})) >= ctlplanes:
                    return True
            except ValueError:
                pass
        if counter > timeout:
            return False
        pprint(f"Waiting 15s for {ctlplanes} ctlplanes to join etcd")
        sleep(15)
        counter += 15


def scale(config, plandir, cluster, overrides, update=False):
    storedparameters = overrides.get('storedparameters', True)
    provider = config.type
    plan = cluster
    data = {'cluster': cluster, 'sslip': False, 'kube': cluster, 'kubetype': 'k0s', 'image': 'centos9stream',
            'sdn': 'kuberouter', 'extra_scripts': [], 'ctlplanes': 1, 'workers': 0, 'enable_worker': False,
            'no_taints': False, 'token_expiry': '0s', 'api_ip': None, 'client': config.client}
    data['basedir'] = '/workdir' if container_mode() else '.'
    clusterdir = os.path.expanduser(f"~/.kcli/clusters/{cluster}")
    if update and not os.path.isfile(f"{clusterdir}/kcli_parameters.yml"):
        return {'result': 'failure', 'reason': f"Missing stored parameters for k0s cluster {cluster}"}
    if not os.path.exists(clusterdir):
        warning(f"Creating {clusterdir} from your input (auth creds will be missing)")
        overrides['cluster'] = cluster
        first_vm = f"{cluster}-ctlplane-0"
        first_ip, first_vmport = _ssh_credentials(config.k, first_vm)[1:]
        data['first_ip'] = first_ip
        domain = overrides.get('domain')
        if domain is None:
            domaincmd = "grep DOMAIN= /root/bootstrap.sh"
            domaincmd = ssh(first_vm, ip=first_ip, user='root', tunnel=config.tunnel,
                            tunnelhost=config.tunnelhost, tunnelport=config.tunnelport, tunneluser=config.tunneluser,
                            insecure=True, cmd=domaincmd, vmport=first_vmport)
            domain_out = os.popen(domaincmd).read().strip()
            if '=' in domain_out:
                data['domain'] = domain_out.split('=', 1)[1]
        os.makedirs(f"{clusterdir}/auth", exist_ok=True)
    if (update or storedparameters) and os.path.exists(f"{clusterdir}/kcli_parameters.yml"):
        with open(f"{clusterdir}/kcli_parameters.yml", 'r') as install:
            installparam = safe_load(install)
            data.update(installparam)
            plan = installparam.get('plan', plan)
    data.update(overrides)
    if 'first_ip' not in data or data['first_ip'] is None:
        first_info = config.k.info(f'{cluster}-ctlplane-0') or config.k.info(f'{cluster}-ctlplane-1') or {}
        data['first_ip'] = first_info.get('private_ip') or first_info.get('ip')
    data['scale'] = True
    result = _prepare_update(config, cluster, data, clusterdir)
    if result['result'] != 'success':
        return result
    client = config.client
    pprint(f"Updating on client {client}" if update else f"Scaling on client {client}")
    vmrules_all_names = []
    if data.get('vmrules', config.vmrules) and data.get('vmrules_strict', config.vmrules_strict):
        vmrules_all_names = [list(entry.keys())[0] for entry in data.get('vmrules', config.vmrules)]
    os.chdir(os.path.expanduser("~/.kcli"))
    for role in ['ctlplanes', 'workers']:
        role_overrides = data.copy()
        if role == 'ctlplanes':
            if not update and role_overrides.get('ctlplanes', 1) <= 1:
                continue
            if data['ctlplanes'] > 1 and provider not in cloud_providers and not data.get('api_service') \
               and ('virtual_router_id' not in role_overrides or 'auth_pass' not in role_overrides):
                warning("Scaling up of ctlplanes won't work cleanly without virtual_router_id and auth_pass")
        if role == 'workers' and role_overrides.get('workers', 0) == 0:
            continue
        if vmrules_all_names:
            reg = re.compile(f'{cluster}-{role[:-1]}-[0-9]+')
            vmrules_names = [name for name in vmrules_all_names if reg.match(name)]
            if len(vmrules_names) != role_overrides.get(role, 1):
                warning(f"Adjusting {role} number to vmrule entries")
                role_overrides[role] = len(vmrules_names)
            role_overrides['vmrules_names'] = sorted(vmrules_names)
        threaded = data.get('threaded', False) or data.get(f'{role}_threaded', False)
        result = config.plan(plan, inputfile=f'{plandir}/{role}.yml', overrides=role_overrides,
                             threaded=threaded, update=update)
        if result['result'] != 'success':
            return result
        elif result.get('newvms', []):
            pprint(f"{role.capitalize()} nodes will join the cluster in a few minutes")
    if storedparameters:
        with NamedTemporaryFile(mode='w', dir=clusterdir, delete=False) as paramfile:
            safe_dump(data, paramfile)
        os.replace(paramfile.name, f"{clusterdir}/kcli_parameters.yml")
    return {'result': 'success'}


def create(config, plandir, cluster, overrides):
    provider = config.type
    k = config.k
    with open(f'{plandir}/kcli_default.yml') as f:
        data = safe_load(f)
    data.update(overrides)
    fix_typos(data)
    async_install = data.get('async', False)
    if 'keys' not in overrides and get_ssh_pub_key() is None:
        msg = "No usable public key found, which is required for the deployment. Create one using ssh-keygen"
        return {'result': 'failure', 'reason': msg}
    sdn = None if 'sdn' in overrides and overrides['sdn'] is None else data.get('sdn')
    if sdn is not None and sdn.lower() not in valid_sdns:
        msg = f"Invalid sdn, Choose between {','.join(valid_sdns)}"
        return {'result': 'failure', 'reason': msg}
    data['sdn'] = sdn
    version = _normalize_version(data)
    data['cluster'] = cluster
    plan = data.get('plan') or cluster
    data['kube'] = cluster
    data['kubetype'] = 'k0s'
    data['client'] = config.client
    storedparameters = data.get('storedparameters', True)
    autolabel = data.get('autolabel', True)
    data['cloud_lb'] = overrides.get('cloud_lb', provider in cloud_providers and data['ctlplanes'] > 1)
    cloud_lb = data['cloud_lb']
    cloud_dns = data['cloud_dns']
    cloud_storage = data['cloud_storage']
    autoscale = data.get('autoscale')
    ctlplanes = data.get('ctlplanes', 1)
    workers = data.get('workers', 0)
    domain = data.get('domain', 'karmalabs.corp')
    if workers < 0:
        return {'result': 'failure', 'reason': 'Invalid number of workers'}
    if ctlplanes < 1:
        msg = "Invalid number of ctlplanes"
        return {'result': 'failure', 'reason': msg}
    if ctlplanes > 1 and provider in cloud_providers and not cloud_lb:
        msg = "Multiple ctlplanes require cloud_lb to be set to True"
        return {'result': 'failure', 'reason': msg}
    network = data.get('network', 'default')
    api_ip = data.get('api_ip')
    if ctlplanes > 1 or api_ip is not None or (cloud_lb and provider in cloud_providers):
        if provider in cloud_providers:
            if api_ip is None:
                api_ip = f"api.{cluster}.{domain}"
                data['api_ip'] = api_ip
        elif api_ip is None:
            networkinfo = k.info_network(network)
            if not networkinfo:
                msg = f"Issue getting network {network}"
                return {'result': 'failure', 'reason': msg}
            if provider in ['kvm', 'utm'] and networkinfo['type'] == 'routed':
                cidr = networkinfo['cidr']
                if cidr == 'N/A':
                    msg = "Couldn't gather an api_ip from your specified network"
                    return {'result': 'failure', 'reason': msg}
                if ':' in cidr:
                    msg = "IPv6 api_ip is not supported for k0s"
                    return {'result': 'failure', 'reason': msg}
                api_ip = str(get_new_vip(config.client, network) or ip_network(cidr)[-3])
                warning(f"Using {api_ip} as api_ip")
                data['api_ip'] = api_ip
                data['automatic_api_ip'] = True
            elif provider == 'kubevirt':
                selector = {'kcli/plan': plan, 'kcli/role': 'ctlplane'}
                service_type = "LoadBalancer" if k.access_mode == 'LoadBalancer' else 'ClusterIP'
                api_ip = config.k.create_service(f"{cluster}-api", config.k.namespace, selector, _type=service_type,
                                                 ports=[6443, 8132, 8133, 9443])
                if api_ip is None:
                    msg = "Couldn't get a kubevirt api_ip from service"
                    return {'result': 'failure', 'reason': msg}
                data['api_service'] = True
                pprint(f"Using api_ip {api_ip}")
                data['api_ip'] = api_ip
            else:
                msg = "You need to define api_ip in your parameters file"
                return {'result': 'failure', 'reason': msg}
        if ':' in str(api_ip):
            msg = "IPv6 api_ip is not supported for k0s"
            return {'result': 'failure', 'reason': msg}
        if provider not in cloud_providers and not data.get('api_service'):
            if data.get('virtual_router_id') is None:
                data['virtual_router_id'] = hash(cluster) % 254 + 1
            pprint(f"Using keepalived virtual_router_id {data['virtual_router_id']}")
            if data.get('auth_pass') is None:
                data['auth_pass'] = ''.join(choice(ascii_letters + digits) for i in range(5))
    data['basedir'] = '/workdir' if container_mode() else '.'
    image = data.get('image', 'centos9stream')
    clusterdir = os.path.expanduser(f"~/.kcli/clusters/{cluster}")
    if os.path.exists(clusterdir):
        msg = f"Remove existing directory {clusterdir} or use --force"
        return {'result': 'failure', 'reason': msg}
    if which('kubectl') is None:
        get_kubectl()
    os.makedirs(f"{clusterdir}/auth", exist_ok=True)
    if async_install and (ctlplanes > 1 or workers > 0):
        warning("Waiting for ctlplane-0 bootstrap to generate k0s join tokens before deploying additional nodes")
    result = config.plan(plan, inputfile=f'{plandir}/bootstrap.yml', overrides=data)
    if result['result'] != 'success':
        return result
    first_info = config.k.info(f'{cluster}-ctlplane-0')
    first_ip = first_info.get('private_ip') or first_info.get('ip')
    data['first_ip'] = first_ip
    if storedparameters:
        with open(f"{clusterdir}/kcli_parameters.yml", 'w') as p:
            installparam = overrides.copy()
            installparam['api_ip'] = api_ip
            if data.get('api_service'):
                installparam['api_service'] = True
            if 'virtual_router_id' in data and data['virtual_router_id'] is not None:
                installparam['virtual_router_id'] = data['virtual_router_id']
            if 'auth_pass' in data and data['auth_pass'] is not None:
                installparam['auth_pass'] = data['auth_pass']
            if 'automatic_api_ip' in data:
                installparam['automatic_api_ip'] = True
            installparam['client'] = config.client
            installparam['plan'] = plan
            installparam['cluster'] = cluster
            installparam['kubetype'] = 'k0s'
            installparam['domain'] = domain
            installparam['network'] = network
            installparam['ctlplanes'] = ctlplanes
            installparam['workers'] = workers
            installparam['image'] = image
            installparam['first_ip'] = first_ip
            installparam['sdn'] = sdn
            installparam['enable_worker'] = data.get('enable_worker', False)
            installparam['no_taints'] = data.get('no_taints', False)
            installparam['token_expiry'] = data.get('token_expiry', '0s')
            installparam['cloud_lb'] = cloud_lb
            if version:
                installparam['version'] = version
            safe_dump(installparam, p, default_flow_style=False, encoding='utf-8', allow_unicode=True)
    if ctlplanes > 1:
        pprint("Deploying extra ctlplanes")
        ctlplane_threaded = data.get('threaded', False) or data.get('ctlplanes_threaded', False)
        result = config.plan(plan, inputfile=f'{plandir}/ctlplanes.yml', overrides=data, threaded=ctlplane_threaded)
        if result['result'] != 'success':
            return result
    if cloud_lb and provider in cloud_providers:
        if cloud_dns:
            config.k.delete_dns(f'api.{cluster}', domain=domain)
        if provider == 'aws':
            data['vpcid'] = config.k.get_vpcid_of_vm(f"{cluster}-ctlplane-0")
        result = config.plan(plan, inputfile=f'{plandir}/cloud_lb_api.yml', overrides=data)
        if result['result'] != 'success':
            return result
    if workers > 0:
        pprint("Deploying workers")
        if 'name' in data:
            del data['name']
        os.chdir(os.path.expanduser("~/.kcli"))
        worker_threaded = data.get('threaded', False) or data.get('workers_threaded', False)
        result = config.plan(plan, inputfile=f'{plandir}/workers.yml', overrides=data, threaded=worker_threaded)
        if result['result'] != 'success':
            return result
    if async_install:
        success(f"K0s cluster {cluster} deployed!!!")
        if ctlplanes == 1 and workers == 0:
            info2(f"get kubeconfig from {cluster}-ctlplane-0 /root")
        else:
            info2(f"export KUBECONFIG=$HOME/.kcli/clusters/{cluster}/auth/kubeconfig")
        return {'result': 'success'}
    success(f"K0s cluster {cluster} deployed!!!")
    info2(f"export KUBECONFIG=$HOME/.kcli/clusters/{cluster}/auth/kubeconfig")
    info2("export PATH=$PWD:$PATH")
    if provider in cloud_providers and cloud_lb:
        if cloud_dns:
            wait_cloud_dns(cluster, domain)
        else:
            lb = _get_cloud_lb(config, cluster)
            if lb is not None:
                update_etc_hosts(cluster, domain, gethostbyname(lb))
    os.environ['KUBECONFIG'] = f"{clusterdir}/auth/kubeconfig"
    controller_as_worker = data.get('enable_worker', False) or workers == 0
    if ctlplanes > 1 and not controller_as_worker:
        if not _wait_for_controllers(config, cluster, ctlplanes):
            msg = "Timeout waiting for all ctlplanes to join etcd"
            return {'result': 'failure', 'reason': msg}
    expected_nodes = (ctlplanes + workers) if controller_as_worker else workers
    if expected_nodes > 0:
        ready = wait_for_nodes(expected_nodes)
        if not ready:
            msg = "Timeout waiting for all nodes to join"
            return {'result': 'failure', 'reason': msg}
    if autoscale:
        config.import_in_kube(network=network, secure=True)
        with NamedTemporaryFile(mode='w+t') as temp:
            commondir = os.path.dirname(pprint.__code__.co_filename)
            autoscale_overrides = {'cluster': cluster, 'kubetype': 'k0s', 'workers': workers, 'replicas': 1}
            autoscale_data = config.process_inputfile(cluster, f"{commondir}/autoscale.yaml.j2",
                                                      overrides=autoscale_overrides)
            temp.write(autoscale_data)
            autoscalecmd = f"kubectl create -f {temp.name}"
            call(autoscalecmd, shell=True)
    if provider in cloud_providers and cloud_storage:
        if provider == 'aws':
            pprint("Deploying cloud storage class")
            deploy_cloud_storage(config, cluster)
    if autolabel:
        autolabelcmd = 'kubectl apply -f https://raw.githubusercontent.com/karmab/autolabeller/main/autorules.yml'
        call(autolabelcmd, shell=True)
    return {'result': 'success'}
