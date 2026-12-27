* Five-transistor OTA open-loop AC & DC operating-point testbench (mock180 / ngspice)
* Uses a unity-gain DC feedback inductor (Lfb) and AC-shorting capacitor (Cfb)
* so DC bias stays locked at vcm across corners while AC loop breaks above mHz,
* and a matched diode-connected replica NMOS (Mbias) to generate vbias from ibias.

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

.op
.ac dec 40 1 1e9
.save v(out) i(vdd)
