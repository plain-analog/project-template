* Five-transistor OTA open-loop AC & DC operating-point testbench (mock180 / ngspice)
* Uses a unity-gain DC feedback inductor (Lfb) and AC-shorting capacitor (Cfb)
* so DC bias stays locked at vcm across corners while AC loop breaks above mHz,
* and a matched diode-connected replica NMOS (Mbias) to generate vbias from ibias.
* @RNL(type="header") {
*   @VERSION("0.4");
*   @USE-PACKAGE(name="rnl-std-all", version="0.4");
*   @DEVICE(model="nch", terminals=["d", "g", "s", "b"], type="nmos");
* }

.option filetype=ascii

Vdd vdd 0 dc {vdd}
Vdd_bias vdd_bias 0 dc {vdd}
Ibias vdd_bias vbias dc {ibias}
Mbias vbias vbias 0 0 nch w=6u l=1.2u

Vcm cm 0 dc {vcm}
Vinp inp cm dc 0 ac 1

* DC unity-gain feedback servo, open at AC (>= 1 Hz)
Lfb out inn 1e9
Cfb inn cm 1e3

* Output capacitive load
Cload out 0 {cload}

* DUT socket (pins match ifc ota-5t: inp inn out vbias vdd vss)
X0 inp inn out vbias vdd 0 ota_5t

* @RNL {
*   &vdd @ADD-TO $SUPPLY_NET_SET;
*   &vbias @ADD-TO $BIAS_NET_SET;
*   %bias_branch = {#Ibias #Mbias} @AS $BRANCH;
*   #Mbias @AS $DIODE_CONNECTED;
*   {#Ibias #Mbias} @AS $BIAS_CIRCUIT;
*   %fb_loop = #X0(forward) #Lfb(feedback) @AS $FEEDBACK_LOOP;
*   #Vdd @PLACE(-34, 4) => @ORIENT("R0");
*   #Vdd_bias @PLACE(-24, 4) => @ORIENT("R0");
*   #Ibias @PLACE(-14, 4) => @ORIENT("R0");
*   #Mbias @PLACE(-14, -4) => @ORIENT("R0");
*   #Vinp @PLACE(-2, 0) => @ORIENT("R0");
*   #Vcm @PLACE(-2, -7) => @ORIENT("R0");
*   #Cfb @PLACE(6, -2) => @ORIENT("R270");
*   #X0 @PLACE(21, 0) => @ORIENT("R0");
*   #Lfb @PLACE(21, -12) => @ORIENT("R270");
*   #Cload @PLACE(36, -4) => @ORIENT("R0");
*   %sup_vdd = $SUPPLY @ATTACH &vdd => @PLACE(-34, 8) => @ORIENT("R0");
*   %gnd_vdd = $GROUND @ATTACH &0 => @PLACE(-34, 0) => @ORIENT("R0");
*   %gnd_vddb = $GROUND @ATTACH &0 => @PLACE(-24, 0) => @ORIENT("R0");
*   %gnd_mbias = $GROUND @ATTACH &0 => @PLACE(-14, -8) => @ORIENT("R0");
*   %gnd_vcm = $GROUND @ATTACH &0 => @PLACE(-2, -11) => @ORIENT("R0");
*   %sup_x0 = $SUPPLY @ATTACH &vdd => @PLACE(22, 6) => @ORIENT("R0");
*   %gnd_x0 = $GROUND @ATTACH &0 => @PLACE(22, -6) => @ORIENT("R0");
*   %gnd_cload = $GROUND @ATTACH &0 => @PLACE(36, -8) => @ORIENT("R0");
*   %bias_src = $BIAS @ATTACH &vbias => @PLACE(-11, 0) => @ORIENT("R270");
*   %bias_x0 = $BIAS @ATTACH &vbias => @PLACE(18, -6) => @ORIENT("R90");
*   %j_vbias = (-14, 0);
*   %j_inn = (10, -2);
*   %j_out = (31, 0);
*   $JUNCTION @ATTACH %j_vbias => @PLACE(-14, 0);
*   $JUNCTION @ATTACH #Vinp:n => @PLACE(-2, -2);
*   $JUNCTION @ATTACH %j_inn => @PLACE(10, -2);
*   $JUNCTION @ATTACH %j_out => @PLACE(31, 0);
*   &vdd @WIRE(mode="straight") {#Vdd::p %sup_vdd::pin};
*   &0 @WIRE(mode="straight") {#Vdd::n %gnd_vdd::pin};
*   &0 @WIRE(mode="straight") {#Vdd_bias::n %gnd_vddb::pin};
*   &vdd_bias @WIRE(mode="straight") {#Vdd_bias::p (-24, 8) (-14, 8) #Ibias::p};
*   &vbias @WIRE(mode="straight") {#Ibias::n %j_vbias};
*   &vbias @WIRE(mode="straight") {%j_vbias #Mbias::d};
*   &vbias @WIRE(mode="straight") {%j_vbias (-18, 0) (-18, -4) #Mbias::g};
*   &vbias @WIRE(mode="straight") {%j_vbias %bias_src::pin};
*   &0 @WIRE(mode="straight") {#Mbias::s %gnd_mbias::pin};
*   &cm @WIRE(mode="straight") {#Vcm::p #Vinp::n};
*   &cm @WIRE(mode="straight") {#Vinp::n #Cfb::n};
*   &0 @WIRE(mode="straight") {#Vcm::n %gnd_vcm::pin};
*   &inp @WIRE(mode="straight") {#Vinp::p #X0::inp};
*   &inn @WIRE(mode="straight") {#Cfb::p %j_inn};
*   &inn @WIRE(mode="straight") {%j_inn #X0::inn};
*   &inn @WIRE(mode="straight") {%j_inn (10, -12) #Lfb::n};
*   &vdd @WIRE(mode="straight") {#X0::vdd %sup_x0::pin};
*   &0 @WIRE(mode="straight") {#X0::vss %gnd_x0::pin};
*   &vbias @WIRE(mode="straight") {#X0::vbias (20, -6) %bias_x0::pin};
*   &out @WIRE(mode="straight") {#X0::out %j_out};
*   &out @WIRE(mode="straight") {%j_out (31, -12) #Lfb::p};
*   &out @WIRE(mode="straight") {%j_out (36, 0) #Cload::p};
*   &0 @WIRE(mode="straight") {#Cload::n %gnd_cload::pin};
*   #Mbias @TEXT("${w}/${l}", key="wl", dx=1.6, dy=-1.5, halign="start");
* }

.op
.ac dec 40 1 1e9
.save v(out) i(vdd)
