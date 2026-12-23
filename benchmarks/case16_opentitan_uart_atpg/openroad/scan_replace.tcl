# Case 16: map OpenTitan UART functional flops to SKY130 scan flops.
set synth_v  $::env(OUT_DIR)/synth/uart_sky130.v
set dft_dir  $::env(OUT_DIR)/dft
file mkdir $dft_dir

read_liberty $::env(SKY130_LIB)
read_lef $::env(SKY130_TLEF)
read_lef $::env(SKY130_CLEF)
read_verilog $synth_v
link_design uart

create_clock -name clk_i -period 10.0 [get_ports clk_i]

set_dft_config \
  -max_chains 1 \
  -clock_mixing no_mix

scan_replace
write_verilog $dft_dir/uart_scan_replaced.v
puts "SCAN_REPLACE_DONE"
exit
