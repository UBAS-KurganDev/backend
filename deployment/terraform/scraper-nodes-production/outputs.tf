output "worker_node_urls" {
  description = "Private scraper origins as a comma-separated value for UBAS_AGENT_NODE_URLS."
  value       = join(",", module.nodes.node_internal_urls)
}
