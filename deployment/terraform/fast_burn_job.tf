# Opt-in hourly fast-burn anomaly check (Cloud Run Job + Cloud Scheduler).
# Disabled by default; enable via enable_fast_burn_alert_job = true in env.tfvars.
# When enabling, deploy the built BFF image (which includes scripts/fast_burn_alert.py)
# to this job before the first scheduled execution.

resource "google_project_service" "fast_burn_scheduler_api" {
  for_each = var.enable_fast_burn_alert_job ? local.deploy_project_ids : {}

  project            = each.value
  service            = "cloudscheduler.googleapis.com"
  disable_on_destroy = false
}

resource "google_cloud_run_v2_job" "fast_burn_alert" {
  for_each = var.enable_fast_burn_alert_job ? local.deploy_project_ids : {}

  name                = "${var.project_name}-fast-burn"
  location            = var.google_cloud_region
  project             = each.value
  deletion_protection = false

  template {
    template {
      service_account = google_service_account.app_sa[each.key].email
      max_retries     = 1
      timeout         = "300s"

      containers {
        # Placeholder replaced by CI/CD or gcloud run jobs update with the built BFF image
        image   = "us-docker.pkg.dev/cloudrun/container/job"
        command = ["python", "scripts/fast_burn_alert.py"]
        args    = var.fast_burn_webhook_secret_id != "" ? ["--send"] : []

        resources {
          limits = {
            cpu    = "1"
            memory = "1Gi"
          }
        }

        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = each.value
        }

        env {
          name  = "GOOGLE_CLOUD_BILLING_PROJECT"
          value = lookup(local.env_map, "GOOGLE_CLOUD_BILLING_PROJECT", var.google_cloud_billing_project)
        }

        env {
          name  = "GOOGLE_CLOUD_BILLING_LOCATION"
          value = lookup(local.env_map, "GOOGLE_CLOUD_BILLING_LOCATION", var.billing_export_location)
        }

        env {
          name  = "FINSAVANT_URL"
          value = "https://${local.app_domain_names[each.key]}"
        }

        dynamic "env" {
          for_each = length(var.fast_burn_projects) > 0 ? [1] : []
          content {
            name  = "FAST_BURN_PROJECTS"
            value = join(",", var.fast_burn_projects)
          }
        }

        dynamic "env" {
          for_each = var.fast_burn_webhook_secret_id != "" ? [1] : []
          content {
            name = "FAST_BURN_WEBHOOK_URL"
            value_source {
              secret_key_ref {
                secret  = var.fast_burn_webhook_secret_id
                version = "latest"
              }
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
    ]
  }
}

resource "google_cloud_run_v2_job_iam_member" "fast_burn_scheduler_invoker" {
  for_each = var.enable_fast_burn_alert_job ? local.deploy_project_ids : {}

  project  = each.value
  location = var.google_cloud_region
  name     = google_cloud_run_v2_job.fast_burn_alert[each.key].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.app_sa[each.key].email}"
}

resource "google_cloud_scheduler_job" "fast_burn_alert_schedule" {
  for_each = var.enable_fast_burn_alert_job ? local.deploy_project_ids : {}

  name      = "${var.project_name}-fast-burn-hourly"
  project   = each.value
  region    = var.google_cloud_region
  schedule  = var.fast_burn_schedule
  time_zone = "UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${each.value}/locations/${var.google_cloud_region}/jobs/${google_cloud_run_v2_job.fast_burn_alert[each.key].name}:run"
    headers = {
      "Content-Type" = "application/json"
    }
    body = base64encode("{}")

    oauth_token {
      service_account_email = google_service_account.app_sa[each.key].email
    }
  }

  depends_on = [
    google_project_service.fast_burn_scheduler_api,
    google_cloud_run_v2_job.fast_burn_alert,
    google_cloud_run_v2_job_iam_member.fast_burn_scheduler_invoker,
  ]
}
