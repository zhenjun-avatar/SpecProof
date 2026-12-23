# spi_host onboarding

Stress focus: **multi_clock + clock_gating**

1. `spi_host_synth.core` lists real OT RTL under `${OT_ROOT}/hw/ip/spi_host/rtl/`.
2. In WSL:
   ```bash
   export IP=spi_host
   bash benchmarks/cross_ip_validation/scripts/01_prepare_ip_filelist.sh
   bash benchmarks/cross_ip_validation/scripts/02_synth_ip_sky130.sh
   # then clone Case16 03/04 DFT + Quaigh + Icarus → artifacts/cross_ip_spi_host_out/dft/
   ```
3. Gate artifacts must land in `artifacts/cross_ip_spi_host_out/dft/spi_host_scan_clean.v`.
4. Only then can matrix row M3 mark PASS for this IP.
5. Phase5 toy `case18_spi_host` does **not** count.
