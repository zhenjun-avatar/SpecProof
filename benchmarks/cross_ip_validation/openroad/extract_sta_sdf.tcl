# Cross-IP OpenROAD + OpenSTA physical timing extraction (CTS + parasitics + SDF + STA).
# Env: OUT_DIR, IP, SKY130_LIB, SKY130_TLEF, SKY130_CLEF
# Produces:
#   - ${OUT_DIR}/dft/${IP}_scan.sdf        (IEEE 1497 SDF with cell IOPATH, INTERCONNECT & TIMINGCHECK)
#   - ${OUT_DIR}/dft/${IP}_scan.sta        (OpenSTA min/max setup & hold timing report)
#   - ${OUT_DIR}/dft/${IP}_scan_cts.v      (post-CTS gate-level netlist)

set ip $::env(IP)
set dft_dir $::env(OUT_DIR)/dft
set scan_v $dft_dir/${ip}_scan.v
set scan_def $dft_dir/${ip}_scan.def

read_liberty $::env(SKY130_LIB)
read_lef $::env(SKY130_TLEF)
read_lef $::env(SKY130_CLEF)
read_verilog $scan_v
link_design $ip
if {[file exists $scan_def]} {
  read_def $scan_def
}

# Shift/capture clock + basic I/O constraints for STA/SDF extraction
create_clock -name clk_i -period 10.0 [get_ports clk_i]
set_clock_uncertainty -setup 0.15 [get_clocks clk_i]
set_clock_uncertainty -hold 0.05 [get_clocks clk_i]
set_input_delay 1.0 -clock clk_i [all_inputs]
set_output_delay 1.0 -clock clk_i [all_outputs]

# Run CTS + placement parasitic estimation so OpenSTA exports real clock skew & interconnect delays
catch {
  clock_tree_synthesis -root_buf sky130_fd_sc_hd__clkbuf_4 -buf_list "sky130_fd_sc_hd__clkbuf_1 sky130_fd_sc_hd__clkbuf_2 sky130_fd_sc_hd__clkbuf_4"
  set_propagated_clock [all_clocks]
}
catch {
  estimate_parasitics -placement
}

# Export standard IEEE 1497 SDF for SpecProof COI Dynamic Timing Engine & GLS
write_sdf -divider / $dft_dir/${ip}_scan.sdf

# Export OpenSTA setup (max) and hold (min) reports
report_checks -path_delay min_max -fields {slew cap input_pins nets fanout} -digits 4 > $dft_dir/${ip}_scan.sta
report_clock_skew -setup >> $dft_dir/${ip}_scan.sta
report_clock_skew -hold >> $dft_dir/${ip}_scan.sta

write_verilog $dft_dir/${ip}_scan_cts.v
puts "EXTRACT_STA_SDF_DONE"
exit
