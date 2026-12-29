{{/*
Expand the name of the chart.
*/}}
{{- define "bifrost.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "bifrost.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "bifrost.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels for orchestrator resources.
*/}}
{{- define "bifrost.labels" -}}
helm.sh/chart: {{ include "bifrost.chart" . }}
{{ include "bifrost.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels for the orchestrator pod.
*/}}
{{- define "bifrost.selectorLabels" -}}
app.kubernetes.io/name: {{ include "bifrost.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: orchestrator
{{- end }}

{{/*
Common labels for the sandboxed MCP server.
*/}}
{{- define "bifrost.mcpLabels" -}}
helm.sh/chart: {{ include "bifrost.chart" . }}
{{ include "bifrost.mcpSelectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels for the sandboxed MCP server pod.
*/}}
{{- define "bifrost.mcpSelectorLabels" -}}
app.kubernetes.io/name: {{ include "bifrost.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: mcp
{{- end }}

{{/*
Secret name for the orchestrator.
*/}}
{{- define "bifrost.secretName" -}}
{{- if .Values.secret.existingSecret }}
{{- .Values.secret.existingSecret }}
{{- else }}
{{- printf "%s-secret" (include "bifrost.fullname" .) }}
{{- end }}
{{- end }}

{{/*
Dedicated Secret name for the sandboxed MCP server.
*/}}
{{- define "bifrost.mcpSecretName" -}}
{{- if .Values.mcp.secret.existingSecret }}
{{- .Values.mcp.secret.existingSecret }}
{{- else }}
{{- printf "%s-mcp-secret" (include "bifrost.fullname" .) }}
{{- end }}
{{- end }}

{{/*
PVC names for runtime data and OpenTofu state.
*/}}
{{- define "bifrost.dataPvcName" -}}
{{- if .Values.persistence.data.existingClaim }}
{{- .Values.persistence.data.existingClaim }}
{{- else }}
{{- printf "%s-data" (include "bifrost.fullname" .) }}
{{- end }}
{{- end }}

{{- define "bifrost.tofuPvcName" -}}
{{- if .Values.persistence.tofu.existingClaim }}
{{- .Values.persistence.tofu.existingClaim }}
{{- else }}
{{- printf "%s-tofu" (include "bifrost.fullname" .) }}
{{- end }}
{{- end }}
