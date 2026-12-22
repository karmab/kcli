# GATEWAY_URL=$(oc get llminferenceservice qwen3-0-6b -n my-first-model -o jsonpath='{.status.url}')
# echo $GATEWAY_URL
# curl -k $GATEWAY_URL/v1/chat/completions -H "Content-Type: application/json" -d '{"model": "Qwen/Qwen3-0.6B","messages": [{"role": "user", "content": "Who is Jimi Hendrix?"}],"max_tokens": 100}'
curl -sk https://maas.apps.svai.karmab.sysdeseng.com/my-first-model/qwen3-0-6b/v1/chat/completions -H "Content-Type: application/json" -d '{"model":"Qwen/Qwen3-0.6B","messages":[{"role":"user","content":"Who is Jimi Hendrix?"}],"max_tokens":100}'
