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

# Structured log-based metrics and Cloud Monitoring alert policies for
# Human-in-the-Loop escalations and Security Guardrail blocks.

resource "google_logging_metric" "hitl_expense_review_alerts" {
  project     = var.project_id
  name        = "${replace(var.project_name, "-", "_")}_hitl_review_alerts"
  description = "Counts high-value or flagged expense claims paused at the HITL approval gate."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.project_name}\" AND jsonPayload.metadata.alert_type=\"expense_review\""

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [resource.google_project_service.services]
}

resource "google_logging_metric" "guardrail_blocks" {
  project     = var.project_id
  name        = "${replace(var.project_name, "-", "_")}_guardrail_blocks"
  description = "Counts prompt-injection or policy-bypass attempts blocked by EnterpriseSecurityGuardrailPlugin."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.project_name}\" AND jsonPayload.metadata.event_type=\"guardrail_violation\""

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [resource.google_project_service.services]
}

resource "google_monitoring_alert_policy" "hitl_pending_approval_policy" {
  project      = var.project_id
  display_name = "Expense Sentinel — High-Value Expense Pending Manager Approval"
  combiner     = "OR"

  conditions {
    display_name = "HITL Review Escalation Emitted"

    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.hitl_expense_review_alerts.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  documentation {
    content   = "An expense claim >= USD ${var.hitl_approval_threshold_usd} or flagged for compliance/fraud review is paused awaiting manager approval in the Expense Sentinel Dashboard (`/dashboard`)."
    mime_type = "text/markdown"
  }

  depends_on = [google_logging_metric.hitl_expense_review_alerts]
}
