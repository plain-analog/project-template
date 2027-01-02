* Five-transistor differential OTA (mock180)
* OpenPDK total-width convention (single-finger explicit w/l for flat LVS).
* @RNL(type="header") {
*   @VERSION("0.4");
*   @USE-PACKAGE(name="rnl-std-all", version="0.4");
*   @DEVICE(model="nch", terminals=["d", "g", "s", "b"], type="nmos");
*   @DEVICE(model="pch", terminals=["d", "g", "s", "b"], type="pmos");
* }
.subckt ota_5t inp inn out vbias vdd vss
M1 x    inp   tail vss nch w=8u l=0.6u
M2 out  inn   tail vss nch w=8u l=0.6u
M3 x    x     vdd  vdd pch w=8u l=1.2u
M4 out  x     vdd  vdd pch w=8u l=1.2u
M5 tail vbias vss  vss nch w=6u l=1.2u
* @RNL {
*   &vdd @ADD-TO $SUPPLY_NET_SET;
*   &vss @ADD-TO $GROUND_NET_SET;
*   &vdd @REMOVE-FROM $PORT_FILL_SET;
*   &vss @REMOVE-FROM $PORT_FILL_SET;
*   %dp1 = #M1(left) #M2(right) #M5(tail) @AS $DIFFERENTIAL_PAIR_N;
*   %cm1 = #M3(ref) #M4(out) @AS $CURRENT_MIRROR_P;
*   #M3 @AS $DIODE_CONNECTED;
*   {#M1 #M2} @AS $MATCHED_MOS;
*   {#M3 #M4} @AS $MATCHED_MOS;
*   {#M1:d #M2:d #M5:d #M3:s #M4:s} @CURRENT("in");
*   {#M1:s #M2:s #M5:s #M3:d #M4:d} @CURRENT("out");
*   #M1 @PLACE(0, 0) => @ORIENT("R0");
*   #M2 @PLACE(8, 0) => @ORIENT("MY");
*   #M3 @PLACE(0, 10) => @ORIENT("MY");
*   #M4 @PLACE(8, 10) => @ORIENT("R0");
*   #M5 @PLACE(4, -8) => @ORIENT("R0");
*   %pinp = $IO_PORT @ATTACH &inp => @PLACE(-5, 0) => @ORIENT("R0");
*   %pinn = $IO_PORT @ATTACH &inn => @PLACE(13, 0) => @ORIENT("R180");
*   %pvbias = $IO_PORT @ATTACH &vbias => @PLACE(-2, -8) => @ORIENT("R0");
*   %pout = $IO_PORT @ATTACH &out => @PLACE(12, 5) => @ORIENT("R180");
*   %sup_m3 = $SUPPLY @ATTACH &vdd => @PLACE(0, 14) => @ORIENT("R0");
*   %sup_m4 = $SUPPLY @ATTACH &vdd => @PLACE(8, 14) => @ORIENT("R0");
*   %gnd_m5 = $GROUND @ATTACH &vss => @PLACE(4, -12) => @ORIENT("R0");
*   %j_tail = (4, -4);
*   %j_cm_g = (4, 10);
*   %j_x = (0, 6);
*   %j_out = (8, 5);
*   $JUNCTION @ATTACH %j_tail => @PLACE(4, -4);
*   $JUNCTION @ATTACH %j_cm_g => @PLACE(4, 10);
*   $JUNCTION @ATTACH %j_x => @PLACE(0, 6);
*   $JUNCTION @ATTACH %j_out => @PLACE(8, 5);
*   &inp @WIRE(mode="straight") {%pinp::pin #M1::g};
*   &inn @WIRE(mode="straight") {#M2::g %pinn::pin};
*   &vbias @WIRE(mode="straight") {%pvbias::pin #M5::g};
*   &tail @WIRE(mode="straight") {#M1::s (0, -4) %j_tail};
*   &tail @WIRE(mode="straight") {#M2::s (8, -4) %j_tail};
*   &tail @WIRE(mode="straight") {%j_tail #M5::d};
*   &x @WIRE(mode="straight") {#M3::g %j_cm_g};
*   &x @WIRE(mode="straight") {%j_cm_g #M4::g};
*   &x @WIRE(mode="straight") {#M3::d %j_x};
*   &x @WIRE(mode="straight") {%j_x #M1::d};
*   &x @WIRE(mode="straight") {%j_x (4, 6) %j_cm_g};
*   &out @WIRE(mode="straight") {#M4::d %j_out};
*   &out @WIRE(mode="straight") {%j_out #M2::d};
*   &out @WIRE(mode="straight") {%j_out %pout::pin};
*   &vdd @WIRE(mode="straight") {#M3::s %sup_m3::pin};
*   &vdd @WIRE(mode="straight") {#M4::s %sup_m4::pin};
*   &vss @WIRE(mode="straight") {#M5::s %gnd_m5::pin};
*   #M3 @TEXT("${w}/${l}", key="wl", dx=-1.6, dy=-1.5, halign="end");
*   #M4 @TEXT("${w}/${l}", key="wl", dx=1.6, dy=-1.5, halign="start");
*   #M1 @TEXT("${w}/${l}", key="wl", dx=-1.6, dy=-2.5, halign="end");
*   #M2 @TEXT("${w}/${l}", key="wl", dx=1.6, dy=-2.5, halign="start");
*   #M5 @TEXT("${w}/${l}", key="wl", dx=1.6, dy=-1.5, halign="start");
* }
.ends ota_5t
