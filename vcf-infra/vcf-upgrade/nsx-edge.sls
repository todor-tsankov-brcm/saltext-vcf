{# After ESXi, report on the combined NSX operation or run the separate datapath and
   finalization phase. SDDC Manager determines whether work remains. #}
{% from "vcf-upgrade/component.jinja" import component with context %}
{% from "vcf-upgrade/map.jinja" import by_type with context %}
{% if by_type.get("NSX") %}
{{ component("nsx-edge", "NSX", report_only=true) }}
{% else %}
{{ component("nsx-edge", "NSX_EDGE") }}
{% endif %}
