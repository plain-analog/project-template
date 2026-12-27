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
*   %dp1 = #M1(left) #M2(right) #M5(tail) @AS $DIFFERENTIAL_PAIR_N;
*   %cm1 = #M3(ref) #M4(out) @AS $CURRENT_MIRROR_P;
*   #M3 @AS $DIODE_CONNECTED;
*   {#M1 #M2} @AS $MATCHED_MOS;
*   {#M3 #M4} @AS $MATCHED_MOS;
*   {%dp1 %cm1} @ROUTE-OBJECT;
*   &out @ROUTE-NET;
*   {#M1::d #M2::d #M5::d} @ORIENT("up");
*   #M1::g @ORIENT("left");
*   {#M3::s #M4::s} @ORIENT("up");
*   {#M3::d #M1::d} @ALIGN("x");
*   {#M4::d #M2::d} @ALIGN("x");
*   #M3 #M1 @DISTANCE("top-to-bottom", min=4);
*   {#M1:d #M2:d #M5:d #M3:s #M4:s} @CURRENT("in");
*   {#M1:s #M2:s #M5:s #M3:d #M4:d} @CURRENT("out");
*   $IO_PORT_STUB @ATTACH #M1:g;
*   $IO_PORT_STUB @ATTACH #M2:g;
*   $IO_PORT_STUB @ATTACH #M5:g;
*   %pout = $IO_PORT @ATTACH &out;
*   {%cm1 %pout::pin} @ORDER("left-to-right");
*   &vdd @REMOVE-FROM $PORT_FILL_SET;
*   &vss @REMOVE-FROM $PORT_FILL_SET;
*   #M3 @TEXT("${w}/${l}", key="wl", dx=-1.6, dy=-1.5, halign="end");
*   #M4 @TEXT("${w}/${l}", key="wl", dx=1.6, dy=-1.5, halign="start");
*   #M1 @TEXT("${w}/${l}", key="wl", dx=-1.6, dy=-2.5, halign="end");
*   #M2 @TEXT("${w}/${l}", key="wl", dx=1.6, dy=-2.5, halign="start");
*   #M5 @TEXT("${w}/${l}", key="wl", dx=1.6, dy=-1.5, halign="start");
* }
* @RNL(type="generated", priority="high", author="rnl-solver 0.1", hash="sig2:0bc5c0c88adbcb7e.45b48abc6782497d", circuit="64bf259ad21f0f62", numbering="accaf36627e24b0f") {
*   %ground_stub_M5_s = $GROUND_STUB @ATTACH(gap=3) #M5::s;
*   %supply_stub_M3_s = $SUPPLY_STUB @ATTACH(gap=3) #M3::s;
*   %supply_stub_M4_s = $SUPPLY_STUB @ATTACH(gap=3) #M4::s;
*   %rt1 = (4, -5);
*   %rt2 = (4, 11);
*   %rt3 = (0, 8);
*   %rt4 = (8, 6);
*   #M1 @PLACE(0, 0) => @ORIENT("R0");
*   #M2 @PLACE(8, 0) => @ORIENT("MY");
*   #M3 @PLACE(0, 11) => @ORIENT("MY");
*   #M4 @PLACE(8, 11) => @ORIENT("R0");
*   #M5 @PLACE(4, -8) => @ORIENT("R0");
*   %dp1 @PLACE(4, 0);
*   %#1 @PLACE(0, 0);
*   %#2 @PLACE(4, 0);
*   %cm1 @PLACE(0, 11);
*   %#3 @PLACE(0, 0);
*   %#4 @PLACE(0, 0);
*   %#5 @PLACE(0, 0);
*   %#6 @PLACE(0, 0);
*   %#7 @PLACE(0, 0);
*   %#8 @PLACE(0, 0);
*   %#8::p @PLACE(-3, 0) => @ORIENT("R0");
*   %#9 @PLACE(0, 0);
*   %#9::p @PLACE(11, 0) => @ORIENT("R180");
*   %#10 @PLACE(0, 0);
*   %#10::p @PLACE(1, -8) => @ORIENT("R0");
*   %pout @PLACE(9, 6) => @ORIENT("R180");
*   %ground_stub_M5_s @PLACE(0, 0);
*   %ground_stub_M5_s::g @PLACE(4, -12) => @ORIENT("R0");
*   %supply_stub_M3_s @PLACE(0, 0);
*   %supply_stub_M3_s::s @PLACE(0, 15) => @ORIENT("R0");
*   %supply_stub_M4_s @PLACE(0, 0);
*   %supply_stub_M4_s::s @PLACE(8, 15) => @ORIENT("R0");
*   &tail @WIRE(mode="straight") {#M1::s (0, -5) %rt1};
*   &tail @WIRE(mode="straight") {%rt1 #M5::d};
*   &tail @WIRE(mode="straight") {#M2::s (8, -5) %rt1};
*   &x @WIRE(mode="straight") {#M3::g %rt2};
*   &x @WIRE(mode="straight") {%rt2 #M4::g};
*   &x @WIRE(mode="straight") {#M3::d %rt3};
*   &x @WIRE(mode="straight") {%rt3 (4, 8) %rt2};
*   &x @WIRE(mode="straight") {#M1::d %rt3};
*   &out @WIRE(mode="straight") {#M4::d %rt4};
*   &out @WIRE(mode="straight") {%rt4 %pout::pin};
*   &out @WIRE(mode="straight") {#M2::d %rt4};
*   $JUNCTION @ATTACH %rt1 => @PLACE(4, -5);
*   $JUNCTION @ATTACH %rt2 => @PLACE(4, 11);
*   $JUNCTION @ATTACH %rt3 => @PLACE(0, 8);
*   $JUNCTION @ATTACH %rt4 => @PLACE(8, 6)
* }
.ends ota_5t
* @RNL(type="generated", priority="high", author="rnl-solver 0.1", hash="sig2:1709d40924bb6aa6.62c788150b639a17", circuit="cbf29ce484222325") {}
