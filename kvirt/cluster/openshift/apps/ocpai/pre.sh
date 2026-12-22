PARAMETERS='{{ "-P channel=beta" if ocpai_early_access else "" }}'
OPERATORS="openshift-cert-manager-operator leader-worker-set gpu-operator-certified nfd cluster-observability-operator tempo-product opentelemetry-product kueue-operator"
for operator in $OPERATORS ; do
    kcli create app $operator
done
kcli create app rhods-operator $PARAMETERS
kcli create app rhcl-operator -P namespace=kuadrant-system
