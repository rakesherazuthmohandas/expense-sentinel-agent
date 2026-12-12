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

output "app_service_account_email" {
  description = "Least-privilege application service account email."
  value       = google_service_account.app_sa.email
}

output "logs_bucket_name" {
  description = "GCS bucket storing GenAI completions and telemetry artifacts."
  value       = google_storage_bucket.logs_data_bucket.name
}

output "expense_claims_pubsub_topic" {
  description = "Pub/Sub topic receiving ambient expense claim events."
  value       = google_pubsub_topic.expense_claims.id
}

output "gemini_api_key_secret_id" {
  description = "Secret Manager secret ID storing the optional Gemini API key."
  value       = google_secret_manager_secret.gemini_api_key.secret_id
}
