# rv_core_ibex onboarding

Stress focus: **cross-project CPU style**

1. Fill `*_synth.core` RTL file list from OpenTitan.
2. Run `../scripts/flow_skeleton.sh {ip}` steps A–F (clone Case16).
3. Gate artifacts must land in `artifacts/cross_ip_{ip}_out/dft/`.
4. Only then can matrix row M3/M4 mark PASS.
5. Phase5 toy cases with the same IP *name* do **not** count.
