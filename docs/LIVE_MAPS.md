# Live maps

The MAPS page shows the three maps that set the fuel, with the live position lit up.
Switch between them with the SMOKE, DRIVER and TORQUE tabs.

| Map | Looked up with | Shown as |
|---|---|---|
| Smoke limiter | air mass and rpm | grid; tap to switch between mg and lambda |
| Driver wish | ECU driver demand and rpm | grid |
| Torque limiter | rpm only | line, with the limit and the injected fuel as dots |

The ECU injects the **lowest** of the three, or idle demand if that is higher. The tab
of the map in control lights up in its own colour, whichever one is on screen.

## Using it

1. **Ignition on, engine off.** Wait for TD5 ECU CONNECTED and steady live data.
2. Press **PAGE** to reach the map page, then **TEMPLATE**, then **Read from ECU**. Live
   data pauses for a few seconds.
3. Press **Save as template** and give it a name. The live map page opens.
4. Start the engine and drive. The lit cells follow the engine.
5. After about 20 readings each map shows **Map matches ECU** or **Map does not
   match**. This compares what the map gives with what the ECU reports. Judge it at
   steady revs and pedal, because the inputs are read a moment apart. The driver map
   shows **From ECU demand** instead; see below.

The maps are only read when you press the button. The template last used is loaded on
every start. After a remap, read again and save a new template; an old one is never
replaced. If what was read is the same as a saved template, that one is used.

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

## Position in the driver map

The position is worked back from the driver demand the ECU reports (PID 0x1D) and rpm:
it is the place in the map that gives that demand. It works for any pedal, whichever
way its tracks run. It relies on two things:

- The template must be the map in the ECU. The page only says **Map does not match** if
  the ECU asks for more or less than the map can give at that rpm.
- Where the map is flat, several positions give the same fuel, so a range is shown.

The pedal's own tracks are logged as `pedal_1` to `pedal_3` and `pedal_supply` (PID 0x1B,
bytes 3-10, taken as mV; not verified). `driver_pos` in a recording is the map position.

## Colours

The cells in use now are bright white, with the thickest outline on the one that counts
most, and their rpm and column headings turn white too. The other cells run from green
(least fuel in this map) through yellow to red (most fuel). Tap the smoke map for lambda:
there red is 1.10 or richer and green is 1.60 or leaner, the same for every map.

## Volumetric efficiency

`ve` in a recording, and the VE on the smoke page, is `air_mass_maf / air_mass_map` in %.
Both come in the same reply. The ECU's MAP air mass equals 1735.7 x MAP (kPa) / intake
temperature (K) mg per stroke, which is a completely full cylinder. That was checked on one
public TD5 log, 273 readings, not on this car. VE takes on any MAF, MAP or temperature
sensor error, reads low while the EGR valve is open, and climbs well above 100 % with boost
if air leaks out after the MAF. Use steady driving, not idle or overrun.

## How fresh the values are

The screen updates after every reply. RPM and fuelling are asked for most often and
the rest take turns. On the map page nearly all turns go to rpm and fuelling, so
speed, boost and MAF update only every couple of seconds there, in recordings too.

The pause between requests starts at 50 ms and shortens to 30 ms while the ECU keeps
answering. A missed reply puts it back to 50 ms, and it will not go as short again. If
the link drops it stays at 50 ms. To switch this off, set `PID_GAP_MIN = 0.050` in
`td5_comms.py`. A sensor that stops answering is blanked after three misses.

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
