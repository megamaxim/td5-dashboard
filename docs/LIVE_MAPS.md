# Live maps

The MAPS page shows the three maps that set the fuel, with the live position lit up.
Switch between them with the SMOKE, DRIVER and TORQUE tabs.

| Map | Looked up with | Shown as |
|---|---|---|
| Smoke limiter | air mass and rpm | grid; tap to switch between mg and lambda |
| Driver wish | pedal and rpm | grid |
| Torque limiter | rpm only | line, with the limit and the injected fuel as dots |

The ECU injects the **lowest** of the three, or idle demand if that is higher. The tab
of the map in control lights up in its own colour, whichever one is on screen.

## Using it

1. **Ignition on, engine off.** When the dashboard connects it reads the three maps from
   the ECU, which should take a few seconds, and opens **Map templates**.
2. Press **Save as template** and give it a name. The live map page opens.
3. Start the engine and drive. The lit cells follow the engine.
4. After about 20 readings each map shows **Map matches ECU** or **Map does not
   match**. This compares what the map gives with what the ECU reports. Judge it at
   steady revs and pedal, because the inputs are read a moment apart. The driver map
   is only checked with the pedal pressed.

On later starts the maps are read again and compared with your templates. If they are
the same as one of them it is used without asking. If not, for example after a remap,
you are asked to save the new ones. An old template is never replaced.

If the engine is already running when it connects, nothing is read and the template last
used is shown. You can read at any time with **TEMPLATE**, then **Read from ECU**; live
data pauses while it does.

Templates are files in `map_templates/`, which git ignores. Delete a file to remove one.

## Reading is all it does

The read uses service 0x23 at these addresses, set in `engine_maps.py` for an NNN000120:

| Map | Address |
|---|---|
| Smoke | 0x13CCD6 |
| Driver | 0x13CAA0 |
| Torque | 0x13CE44 |

Nothing is ever written to the ECU. Every reply is checked and asked for again if it is
garbled, and all three maps must arrive or none are used. The method comes from a
captured read of an NNN500030 in
[hairyone/TD5Tester](https://github.com/hairyone/TD5Tester). If your ECU refuses, make a
template from hex editor listings of `$ADDRESS $BYTE` lines instead:

    python3 engine_maps.py NAME smoke.txt driver.txt torque.txt

While the map page is showing, what the map needs is read every cycle and the other
sensors take turns in between. Speed, boost and MAF update only every couple of
seconds until you change page, in recordings too.

**Pedal** comes from PID 0x1B, bytes 7-8 (/100 %). That is from TD5Tester's notes and
its log, not checked on other cars. If the driver map does not match while the other
two do, suspect this first.

## Fuelling data: PID 0x1D

All values are 16-bit, high byte first, and belong to the same instant.

| Bytes | Field | Scale |
|---|---|---|
| 3-4 | Driver demand (signed) | /100 mg |
| 5-6 | Air mass from MAF | /10 mg |
| 7-8 | Air mass from MAP and air temperature | /10 mg |
| 9-10 | Injection quantity (commanded) | /100 mg |
| 11-12 | Unknown. TD5Tester calls it "AF ratio", but it is not | |
| 13-14 | **Smoke limit** | /100 mg |
| 15-16 | **Torque limit** | /100 mg |
| 17-18 | Idle demand (signed) | /100 mg |

TD5Tester has the smoke and torque names the other way round, marked with question
marks. In its sample log bytes 13-14 follow air mass closely and 15-16 mostly
follow rpm.

## Fix: injection quantity was reading air mass

Earlier versions read `inj_qty` from bytes `7,9`, which is the MAP air mass, so
injection quantity, AFR, fuel flow and economy were wrong. The old setting in your
own `sensors.cfg` is corrected at startup. In older CSVs ignore those columns;
`inj_qty_raw / 10` is the MAP air mass in mg/stroke.
