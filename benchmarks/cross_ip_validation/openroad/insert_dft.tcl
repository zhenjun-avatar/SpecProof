# Cross-IP: SKY130 scan replace + place + insert_dft.
# Env: OUT_DIR, IP, SKY130_LIB, SKY130_TLEF, SKY130_CLEF
set ip $::env(IP)
set synth_v $::env(OUT_DIR)/synth/${ip}_sky130.v
set dft_dir $::env(OUT_DIR)/dft
file mkdir $dft_dir

read_liberty $::env(SKY130_LIB)
read_lef $::env(SKY130_TLEF)
read_lef $::env(SKY130_CLEF)
read_verilog $synth_v
link_design $ip

create_clock -name clk_i -period 10.0 [get_ports clk_i]

set_dft_config -max_chains 1 -clock_mixing no_mix
scan_replace

initialize_floorplan -utilization 40 -aspect_ratio 1.0 -core_space 2.0 -site unithd
make_tracks
place_pins -hor_layers met3 -ver_layers met2
global_placement -density 0.50
detailed_placement

preview_dft -verbose
insert_dft

write_verilog $dft_dir/${ip}_scan.v
write_def $dft_dir/${ip}_scan.def
puts "INSERT_DFT_DONE"
exit
