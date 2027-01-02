# Production and its digital twin as two GKE Standard clusters on separate VPCs.
#
# Defaults are sized for a short test run of the demo workloads: two zonal clusters with two
# e2-standard-2 nodes each. See infra/terraform/gke/README.md for the cost, the access it
# needs and how to bring it up and tear it down.
terraform {
  required_version = ">= 1.5"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

variable "project" { type = string }
variable "region" { type = string }
variable "zone" {
  type        = string
  default     = ""
  description = "A zone in the region for zonal clusters (cheaper, one is covered by the GKE free tier). Empty makes regional clusters, with nodes in every zone."
  validation {
    condition     = var.zone == "" || startswith(var.zone, "${var.region}-")
    error_message = "The zone must be in the chosen region."
  }
}
variable "admin_cidr" {
  type = string
  validation {
    condition     = can(cidrnetmask(var.admin_cidr)) && try(tonumber(split("/", var.admin_cidr)[1]) >= 24, false)
    error_message = "Restrict API access to a /24 or smaller administrative IPv4 network."
  }
}
variable "node_service_account" {
  type        = string
  description = "Email of a dedicated GKE node account with node and registry read permissions."
}
variable "machine_type" {
  type    = string
  default = "e2-standard-2"
}
variable "node_count" {
  type        = number
  default     = 2
  description = "Nodes per zone in each cluster."
  validation {
    condition     = var.node_count >= 1 && var.node_count <= 10
    error_message = "Use between 1 and 10 nodes per zone."
  }
}
variable "disk_size_gb" {
  type    = number
  default = 30
}
variable "deletion_protection" {
  type        = bool
  default     = true
  description = "Set false for a test pair you mean to destroy with terraform destroy."
}

provider "google" {
  project = var.project
  region  = var.region
}

locals {
  pairs    = { prod = 0, twin = 1 }
  location = var.zone != "" ? var.zone : var.region
}

resource "google_compute_network" "pair" {
  for_each                = local.pairs
  name                    = "twyn-${each.key}"
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "pair" {
  for_each                 = local.pairs
  name                     = "twyn-${each.key}"
  network                  = google_compute_network.pair[each.key].id
  ip_cidr_range            = "10.${each.value}.0.0/20"
  private_ip_google_access = true
  secondary_ip_range {
    range_name    = "pods"
    ip_cidr_range = "10.${each.value}.64.0/18"
  }
  secondary_ip_range {
    range_name    = "services"
    ip_cidr_range = "10.${each.value}.16.0/20"
  }
}

# Private nodes have no public address, so they pull images (ghcr.io, Docker Hub) through NAT.
# This is node egress only. In the twin, pods stay fenced in by the NetworkPolicies from
# infra/k8s/twin-isolation, which infra/gke/up.sh applies and check.sh proves.
resource "google_compute_router" "pair" {
  for_each = local.pairs
  name     = "twyn-${each.key}"
  region   = var.region
  network  = google_compute_network.pair[each.key].id
}

resource "google_compute_router_nat" "pair" {
  for_each                           = local.pairs
  name                               = "twyn-${each.key}"
  router                             = google_compute_router.pair[each.key].name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
  log_config {
    enable = true
    filter = "ERRORS_ONLY"
  }
}

resource "google_container_cluster" "pair" {
  for_each              = local.pairs
  name                  = "twyn-${each.key}"
  location              = local.location
  network               = google_compute_network.pair[each.key].id
  subnetwork            = google_compute_subnetwork.pair[each.key].id
  initial_node_count    = var.node_count # per zone
  deletion_protection   = var.deletion_protection
  enable_shielded_nodes = true
  # Dataplane V2 enforces NetworkPolicy, which the twin's isolation depends on.
  datapath_provider = "ADVANCED_DATAPATH"
  release_channel { channel = "REGULAR" }
  workload_identity_config { workload_pool = "${var.project}.svc.id.goog" }
  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }
  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = false
    master_ipv4_cidr_block  = "172.16.${each.value}.0/28"
  }
  master_authorized_networks_config {
    cidr_blocks { cidr_block = var.admin_cidr }
  }
  node_config {
    service_account = var.node_service_account
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
    machine_type    = var.machine_type
    disk_size_gb    = var.disk_size_gb
    disk_type       = "pd-standard"
    workload_metadata_config { mode = "GKE_METADATA" }
  }
}

output "cluster_names" {
  value = { for key, c in google_container_cluster.pair : key => c.name }
}

output "location" {
  value = local.location
}

# The API server proxy reaches twin pods from the control plane's range. infra/gke/up.sh
# passes this to allow-service-probes.sh.
output "twin_control_plane_cidr" {
  value = google_container_cluster.pair["twin"].private_cluster_config[0].master_ipv4_cidr_block
}

output "get_credentials" {
  value = {
    for key, c in google_container_cluster.pair :
    key => "gcloud container clusters get-credentials ${c.name} --location ${local.location} --project ${var.project}"
  }
}
