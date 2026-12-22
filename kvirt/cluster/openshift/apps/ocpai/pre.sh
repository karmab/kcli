OPERATORS="openshift-cert-manager-operator leader-worker-set gpu-operator-certified nfd rhods-operator cluster-observability-operator tempo-product opentelemetry-product kueue-operator"
for operator in $OPERATORS ; do
    kcli create app $operator
done
kcli create app rhcl-operator -P namespace=kuadrant-system
