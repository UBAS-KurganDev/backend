module "nodes" {
  source = "../scraper-node"

  folder_id               = var.folder_id
  subnet_id               = var.subnet_id
  node_service_account_id = var.node_service_account_id
  public_ip               = false
  node_count              = var.node_count
  node_token              = var.node_token
  node_allowed_cidrs      = var.node_allowed_cidrs
}
