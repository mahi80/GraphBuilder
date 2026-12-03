# Open-weight models on Azure GPUs (AKS + vLLM)

Bulk extraction is millions of LLM calls. A self-hosted open model on your own GPUs keeps data in your tenant and
turns a per-token bill into a fixed GPU cost. OntologyBuilder talks to it through the `vllm` provider
(any OpenAI-compatible server: vLLM, SGLang, TGI, NVIDIA NIM).

| Model | Size | GPUs | Azure VM (per node) | Manifest |
|---|---|---|---|---|
| **gpt-oss-120b** (default) | 117B MoE, 5.1B active, Apache-2.0 | 1 × 80 GB | `Standard_NC24ads_A100_v4` (1×A100 80GB) or `Standard_NC40ads_H100_v5` | `vllm-gpt-oss-120b.yaml` |
| **DeepSeek-V3.2** | 671B MoE, 37B active | 8 × H200 | `Standard_ND96isr_H200_v5` | `vllm-deepseek-v3.yaml` |

No GPUs to manage? Deploy DeepSeek-V3.2 (or gpt-oss) as a model in **Microsoft Foundry** and use the existing
`foundry` provider with the deployment name. Avoid DeepSeek's own public API for internal documents: it sends data
outside your tenant.

## 1. GPU node pool (check GPU quota for the VM family in your region first)
```bash
az aks nodepool add -g <rg> --cluster-name <aks> -n gpu \
  --node-vm-size Standard_NC24ads_A100_v4 --node-count 1 --min-count 0 --max-count 4 --enable-cluster-autoscaler \
  --node-taints sku=gpu:NoSchedule --labels agentpool=gpu
# NVIDIA device plugin (skip if your cluster uses the GPU operator)
kubectl apply -f https://raw.githubusercontent.com/NVIDIA/k8s-device-plugin/v0.17.0/deployments/static/nvidia-device-plugin.yml
```

## 2. Model server
```bash
kubectl create namespace graphbuilder
kubectl -n graphbuilder create secret generic vllm-secrets --from-literal=api-key=$(openssl rand -hex 24) \
  --from-literal=hf-token=<huggingface token, if the model requires one>
kubectl -n graphbuilder apply -f infra/azure/gpu/vllm-gpt-oss-120b.yaml
kubectl -n graphbuilder rollout status deploy/vllm --timeout=30m      # first start downloads the weights
```

## 3. Point OntologyBuilder at it
Use `config/azure-gpu-vllm.env` (everything on the GPUs) or `config/enterprise-mixed.env`
(extraction on the GPUs, ontology learning on Azure OpenAI, Q&A on Claude via Bedrock).
If OntologyBuilder runs outside the cluster, expose vLLM through an internal load balancer and keep the API key.

## Throughput
vLLM batches concurrent requests, so set `GB_EXTRACT_CONCURRENCY` (16–64) and run several workers. Watch GPU
utilisation (`kubectl exec deploy/vllm -- nvidia-smi`); add GPU nodes / replicas until the queue drains at the rate
you need. Run `python -m graphbuilder.cli rag estimate --ws <index>` after a pilot to get real hours per index.
