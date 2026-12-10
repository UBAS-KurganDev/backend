terraform {
  required_version = ">= 1.10.0"

  backend "s3" {
    region                      = "ru-central1"
    use_path_style              = true
    use_lockfile                = true
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_s3_checksum            = true
    endpoints                   = { s3 = "https://storage.yandexcloud.net" }
  }

  required_providers {
    random = {
      source  = "registry.terraform.io/hashicorp/random"
      version = "3.9.1"
    }
    yandex = {
      source  = "registry.terraform.io/yandex-cloud/yandex"
      version = "0.250.0"
    }
  }
}
