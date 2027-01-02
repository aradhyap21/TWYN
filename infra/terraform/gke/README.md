# Twyn on GKE: a real cloud production cluster and its twin

[`main.tf`](main.tf) creates two GKE Standard clusters, `twyn-prod` and `twyn-twin`, each on its
own VPC with private nodes, Cloud NAT for image pulls, Dataplane V2 (so NetworkPolicy is
enforced) and a control plane reachable only from `admin_cidr`.
[`infra/gke/up.sh`](../../gke/up.sh) then deploys exactly what `infra/kind/up.sh` deploys
locally: the three demo services, Prometheus, synthetic traffic, the twin's isolation and
Twyn's seven scoped accounts.

## What it costs

Prices are on-demand list prices for us-central1, checked January 2027. Check the
[GKE pricing page](https://cloud.google.com/kubernetes-engine/pricing) and the
[Google Cloud pricing calculator](https://cloud.google.com/products/calculator) for your region.

| Item | Default setup (zonal, 2 × e2-standard-2 per cluster) | Per hour |
|---|---|---|
| Cluster management fee | 2 clusters × $0.10 | $0.20 |
| GKE free tier credit | $74.40 a month covers one zonal cluster's fee | −$0.10 |
| Nodes | 4 × e2-standard-2 at about $0.067 | $0.27 |
| Boot disks | 4 × 30 GB standard persistent disk | about $0.01 |
| Cloud NAT | 2 gateways, a few VMs, little traffic | about $0.01 to $0.02 |
| **Total** | | **about $0.40 an hour, or $0.30 with the free tier credit** |

- **A test run of about 3 hours costs roughly $1 to $1.50.** Run `terraform destroy` when done.
- **Left running, it costs about $220 to $290 a month.**
- Regional clusters (`zone = ""`) put nodes in every zone of the region, which triples the
  nodes and gets no free tier credit: about $1 an hour with these machines.
- The credit applies once per billing account. If another zonal or Autopilot cluster already
  uses it, count the full $0.20 for the fee.

## What access it needs

- A Google Cloud project with billing enabled.
- `gcloud` signed in as someone with **Kubernetes Engine Admin**, **Compute Network Admin** and
  **Service Account User** on the node account, or Owner on a project made for this. Cluster
  admin in Kubernetes comes with Kubernetes Engine Admin; `up.sh` needs it to create Twyn's roles.
- The GKE and Compute Engine APIs enabled:
  `gcloud services enable container.googleapis.com compute.googleapis.com`.
- A dedicated node service account with `roles/container.defaultNodeServiceAccount` (logging,
  monitoring and Artifact Registry reads). The demo images come from ghcr.io and Docker Hub,
  so no registry permission is needed for them.
- The public IPv4 address of the machine that runs `kubectl` and the API, as a /32 (or a /24 you
  control) for `admin_cidr`. Nothing else can reach the control planes.
- `terraform` 1.5 or later, `kubectl` and the `gke-gcloud-auth-plugin`
  (`gcloud components install gke-gcloud-auth-plugin`).

## Bring it up

```bash
PROJECT=my-twyn-test
gcloud config set project "$PROJECT"
gcloud services enable container.googleapis.com compute.googleapis.com
gcloud iam service-accounts create twyn-nodes
gcloud projects add-iam-policy-binding "$PROJECT" \
  --member "serviceAccount:twyn-nodes@$PROJECT.iam.gserviceaccount.com" \
  --role roles/container.defaultNodeServiceAccount

cd infra/terraform/gke
cat > test.auto.tfvars <<EOF
project              = "$PROJECT"
region               = "us-central1"
zone                 = "us-central1-a"
admin_cidr           = "$(curl -s https://ifconfig.me)/32"
node_service_account = "twyn-nodes@$PROJECT.iam.gserviceaccount.com"
deletion_protection  = false   # a test pair you mean to destroy
EOF
terraform init       # add a GCS backend first if more than one person runs this
terraform plan
terraform apply      # about 10 minutes

cd ../../..
infra/gke/up.sh
export PROD_CONTEXT=gke_${PROJECT}_us-central1-a_twyn-prod TWIN_CONTEXT=gke_${PROJECT}_us-central1-a_twyn-twin
infra/gke/port-forward.sh &
infra/k8s/twin-isolation/check.sh "$TWIN_CONTEXT" "$PROD_CONTEXT"
infra/k8s/rbac/check.sh
```

`*.auto.tfvars` and state files hold your project details: don't commit them.

## Run the twin end-to-end tests against it

The same scripts CI runs on kind work on GKE once the API environment points at it:

```bash
cd apps/api && pip install -e ".[twin]"
sed -e "s/PROJECT/$PROJECT/; s/LOCATION/us-central1-a/" ../../infra/gke/twin.env > /tmp/gke.env
set -a && source ../../infra/kind/twin.env && source /tmp/gke.env && set +a
CONTEXT=$PROD_CONTEXT ../../infra/chaos/inject.sh crashloop user-auth-service
python ../../infra/tests/e2e_dry_run.py
TWYN_PROMOTION_WATCH_SECONDS=90 python ../../infra/tests/e2e_promotion.py
TWYN_PROMOTION_WATCH_SECONDS=90 python ../../infra/tests/e2e_chaos.py   # out of memory, then CPU
```

These change the `production` namespace of `twyn-prod`. Use only this test pair.

## Twyn's own control plane

The control-plane manifests (namespace `twyn-system`, `twyn-api-blue` / `twyn-api-green` behind
the `twyn-api` Service, KEDA autoscaling) live in `infra/k8s/control-plane/`. They are not part of
this Terraform. Install KEDA and apply them to a cluster after it is up, following that folder's
instructions.

## Tear it down

```bash
cd infra/terraform/gke
terraform destroy    # needs deletion_protection = false, applied before destroying
```

Check afterwards that nothing is left billing:
`gcloud container clusters list && gcloud compute routers list && gcloud compute disks list`.
