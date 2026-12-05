# Drover Pipeline Observatory provisioning

`deploy/grafana/drover-pipeline-observatory.json` is a bounded operational
view of one selected Drover Prometheus scrape job. It is not an overall SRE
health dashboard and does not infer HTTP latency, CPU, Redis backlog, active
leases, or optional enrichment readiness.

The dashboard defaults its datasource variable to **Prometheus** and supplies a
job variable. Select the Drover scrape job before interpreting a panel. The
scrape configuration in `deploy/kubernetes/drover-observability.yaml` remains
the 30-second source configuration.

## Audit-cache semantics

The quality audit is cached. When
`drover_metrics_audit_cache_stale=1`, cached quality and coverage gauges can be
placeholder zeroes. The dashboard therefore shows the cache condition and
marks coverage/category panels as **Unknown** (no data) until the cache is
fresh. A last-success timestamp of `0` is likewise shown as unknown, not as an
epoch-age alert. The cached overall-quality panel maps
`drover_quality_status{category="overall",status="unknown"}=1` to
**UNKNOWN**; a zero means only that a cached verdict exists.

Dead-letter and quarantine gauges are retained backlog, not a claim of a new
failure. Harness mixed/unsequenced sequence counts are historical compatibility
context, not a runtime delivery-health alarm. Optional AgentWeave/OpenClaw
enrichment readiness is intentionally excluded from the health surface.

## Integration-owner handoff

The integration owner, not the source-repair worker, deploys this file. Replace
only the dashboard JSON key in the existing Grafana-provisioned ConfigMap; do
not delete the ConfigMap. A merge patch preserves other keys while updating the
same provisioned data item:

~~~sh
namespace=monitoring
configmap=<existing-grafana-dashboard-configmap>
kubectl -n "$namespace" create configmap ignored \
  --from-file=drover-pipeline-observatory.json=deploy/grafana/drover-pipeline-observatory.json \
  --dry-run=client -o json |
  jq '{data: .data}' |
  kubectl -n "$namespace" patch configmap "$configmap" --type merge --patch-file /dev/stdin
~~~

The JSON keeps the canonical `drover-pipeline-observatory` UID. Replacing the
same ConfigMap data migrates the legacy Nexus-UID dashboard through Grafana
provisioning without deleting the ConfigMap or unrelated dashboard data. Check
the provisioning controller/logs after the owner applies the patch; this source
change is not evidence of a live Grafana update.
