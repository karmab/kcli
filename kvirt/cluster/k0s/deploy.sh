#!/usr/bin/env bash
set -euo pipefail

export PATH=/root:/usr/local/bin:$PATH
test -f /etc/profile.d/kcli.sh && source /etc/profile.d/kcli.sh

{% if config_type not in ['aws', 'azure', 'gcp', 'ibm', 'hcloud'] and api_ip != None and not api_service|default(False) and '%s-ctlplane' % cluster in name %}
bash /root/keepalived.sh
{% endif %}

{% set deploy_script = 'bootstrap.sh' if '%s-ctlplane-0' % cluster in name and not scale|default(False) else 'join.sh' %}
bash /root/{{ deploy_script }}

{% for script in extra_scripts|default([]) %}
bash /root/{{ script | basename }}
{% endfor %}
