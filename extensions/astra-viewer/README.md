# Neurodesktop ASTRA viewer

`neurodesk_astra_view` is the read-only ASTRA provenance widget shipped in
Neurodesktop. It validates `astra-spec==0.1.0` (`astra-tools==0.3.0`) projects,
resolves an in-file universe, reads native `.astra/records/` provenance records,
and optionally overlays a legacy Lightcone run manifest, `lc status` output, or
Workflow Run RO-Crate without overstating what that evidence proves.

```python
from neurodesk_astra_view import AstraView

AstraView(
    "astra.yaml",
    universe="choice_a",  # in-file universe ID; omit for default or "" for spec-only
    run="run-manifest.json",  # optional legacy run evidence
)
```

The widget is fully offline. The frontend is a self-contained SVG renderer
shipped in the wheel; no frontend build or network fetch happens at
installation or import time.
