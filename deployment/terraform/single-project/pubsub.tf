# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Ambient event-driven Pub/Sub ingestion pipeline with Dead-Letter Topic and
# authenticated OIDC push delivery into the ADK trigger endpoint.

resource "google_pubsub_topic" "expense_claims" {
  project = var.project_id
  name    = "${var.project_name}-claims"

  depends_on = [resource.google_project_service.services]
}

resource "google_pubsub_topic" "expense_claims_dlq" {
  project = var.project_id
  name    = "${var.project_name}-claims-dlq"

  depends_on = [resource.google_project_service.services]
}

resource "google_service_account" "pubsub_invoker" {
  account_id   = "exp-sentinel-pubsub"
  display_name = "Expense Sentinel Pub/Sub Push Invoker"
  project      = var.project_id

  depends_on = [resource.google_project_service.services]
}

resource "google_cloud_run_v2_service_iam_member" "pubsub_can_invoke_backend" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.app.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.pubsub_invoker.email}"
}

resource "google_pubsub_subscription" "expense_claims_push" {
  project              = var.project_id
  name                 = "${var.project_name}-claims-push"
  topic                = google_pubsub_topic.expense_claims.name
  ack_deadline_seconds = 600

  push_config {
    push_endpoint = "${google_cloud_run_v2_service.app.uri}/apps/app/trigger/pubsub"

    oidc_token {
      service_account_email = google_service_account.pubsub_invoker.email
    }
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.expense_claims_dlq.id
    max_delivery_attempts = 5
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.pubsub_can_invoke_backend,
  ]
}
