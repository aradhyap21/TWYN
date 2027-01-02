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
provider "google" {
  project = var.project
  region  = var.region
}
locals {
  pairs = { prod = 0, twin = 1 }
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
resource "google_container_cluster" "pair" {
  for_each              = local.pairs
  name                  = "twyn-${each.key}"
  location              = var.region
  network               = google_compute_network.pair[each.key].id
  subnetwork            = google_compute_subnetwork.pair[each.key].id
  initial_node_count    = 1 # per zone
  deletion_protection   = true
  enable_shielded_nodes = true
  datapath_provider     = "ADVANCED_DATAPATH"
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
    machine_type    = "e2-standard-4"
    workload_metadata_config { mode = "GKE_METADATA" }
  }
}
output "cluster_names" {
  value = { for key, c in google_container_cluster.pair : key => c.name }
}
