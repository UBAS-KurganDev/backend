provider "yandex" {
  cloud_id  = var.cloud_id
  folder_id = var.folder_id
  zone      = var.zone
}

locals {
  node_names = [
    for index in range(var.node_count) : format(
      "%s-%s-%02d", var.name, var.bootstrap_version, index + 1
    )
  ]
  registry_host          = split("/", var.image)[0]
  manage_network         = var.subnet_id == null
  subnet_id              = local.manage_network ? yandex_vpc_subnet.node[0].id : var.subnet_id
  network_id             = local.manage_network ? yandex_vpc_network.node[0].id : data.yandex_vpc_subnet.existing[0].network_id
  node_zone              = local.manage_network ? var.zone : data.yandex_vpc_subnet.existing[0].zone
  manage_service_account = local.registry_host == "registry.yandexcloud.net" && var.node_service_account_id == null
  service_account_id     = local.manage_service_account ? yandex_iam_service_account.node[0].id : var.node_service_account_id
  node_token = (
    var.node_token != null && var.node_token != ""
    ? var.node_token
    : random_password.node_token.result
  )
  node_urls = [
    for instance in yandex_compute_instance.node :
    "http://${var.public_ip ? instance.network_interface[0].nat_ip_address : instance.network_interface[0].ip_address}:${var.node_port}"
  ]
  cloud_init = [
    for name in local.node_names : templatefile(
      "${path.module}/cloud-init.yaml.tftpl",
      {
        container_name    = name
        image             = var.image
        node_concurrency  = var.node_concurrency
        node_transport    = var.node_transport
        node_max_attempts = var.node_max_attempts
        node_port         = var.node_port
        node_timeout      = var.node_timeout_seconds
        node_token        = local.node_token
        registry_host     = local.registry_host
      }
    )
  ]
}

resource "random_password" "node_token" {
  length  = 48
  special = false
}

resource "yandex_iam_service_account" "node" {
  count = local.manage_service_account ? 1 : 0
  name  = "${var.name}-vm"
}

resource "yandex_resourcemanager_folder_iam_member" "registry_pull" {
  count     = local.manage_service_account ? 1 : 0
  folder_id = var.folder_id
  role      = "container-registry.images.puller"
  member    = "serviceAccount:${local.service_account_id}"
}

resource "yandex_vpc_network" "node" {
  count = local.manage_network ? 1 : 0
  name  = "${var.name}-net"
}

resource "yandex_vpc_subnet" "node" {
  count          = local.manage_network ? 1 : 0
  name           = "${var.name}-subnet"
  zone           = var.zone
  network_id     = yandex_vpc_network.node[0].id
  v4_cidr_blocks = [var.subnet_cidr]
}

data "yandex_vpc_subnet" "existing" {
  count     = local.manage_network ? 0 : 1
  subnet_id = var.subnet_id
}

moved {
  from = yandex_iam_service_account.node
  to   = yandex_iam_service_account.node[0]
}

moved {
  from = yandex_resourcemanager_folder_iam_member.registry_pull
  to   = yandex_resourcemanager_folder_iam_member.registry_pull[0]
}

moved {
  from = yandex_vpc_network.node
  to   = yandex_vpc_network.node[0]
}

moved {
  from = yandex_vpc_subnet.node
  to   = yandex_vpc_subnet.node[0]
}

resource "yandex_vpc_security_group" "node" {
  name       = "${var.name}-sg"
  network_id = local.network_id

  ingress {
    description    = "Scraper node API"
    protocol       = "TCP"
    port           = var.node_port
    v4_cidr_blocks = var.node_allowed_cidrs
  }

  dynamic "ingress" {
    for_each = length(var.ssh_allowed_cidrs) > 0 ? [1] : []
    content {
      description    = "SSH administration"
      protocol       = "TCP"
      port           = 22
      v4_cidr_blocks = var.ssh_allowed_cidrs
    }
  }

  egress {
    description    = "Outbound internet for Docker, registry and agent.ru"
    protocol       = "ANY"
    v4_cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "terraform_data" "bootstrap" {
  count            = var.node_count
  triggers_replace = sha256(local.cloud_init[count.index])
}

resource "yandex_compute_instance" "node" {
  count                     = var.node_count
  name                      = local.node_names[count.index]
  zone                      = local.node_zone
  platform_id               = var.platform_id
  service_account_id        = local.service_account_id
  allow_stopping_for_update = true

  resources {
    cores         = var.cores
    memory        = var.memory_gb
    core_fraction = var.core_fraction
  }

  boot_disk {
    initialize_params {
      image_id = data.yandex_compute_image.ubuntu.image_id
      type     = var.disk_type
      size     = var.disk_size_gb
    }
  }

  network_interface {
    subnet_id          = local.subnet_id
    nat                = var.public_ip
    security_group_ids = [yandex_vpc_security_group.node.id]
  }

  metadata = merge(
    { "user-data" = local.cloud_init[count.index] },
    var.queue_host == null ? {} : { "ubas-queue-host" = var.queue_host },
    var.redis_host == null ? {} : { "ubas-redis-host" = var.redis_host },
    var.ssh_public_key == "" ? {} : {
      "ssh-keys" = "ubuntu:${var.ssh_public_key}"
    },
  )

  scheduling_policy {
    preemptible = var.preemptible
  }

  lifecycle {
    replace_triggered_by = [terraform_data.bootstrap[count.index]]
  }

  depends_on = [yandex_resourcemanager_folder_iam_member.registry_pull]
}

data "yandex_compute_image" "ubuntu" {
  family = var.image_family
}
