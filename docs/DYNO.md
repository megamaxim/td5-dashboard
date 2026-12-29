# Dyno page

Power and torque from one full-throttle pull on the road. It only reads values the
dashboard reads anyway. Nothing is written to the ECU.

**Use a private road or track, or somewhere the speeds are legal and the road is empty.
Set it up while parked. The run starts and ends by itself, so nothing needs touching on
the move. Better still, have a passenger work the screen.** In 3rd gear, 4000 rpm is
about 104 km/h (from the gear ratio seen in two recordings of this truck).

## First time

1. **SETUP, weight.** The truck as driven, with fuel, load and people. A weighbridge is
   best. There is no default, because power is in direct proportion to it.
2. **SETUP, true speed.** Hold a steady speed and compare the ECU's speed with a GPS.
   GPS 98 with 100 on the screen is 98 %. An error of 1 % in speed is 2 % in power.
   Changing it clears the coast test, so do it first.
3. **SETUP, COAST TEST.** Get to about 80 km/h on a level road, go into neutral, let the
   clutch up and roll down to 35 km/h. Leave the engine running and do not brake. Then
   do it again the other way. This measures tyre and air resistance. Without it the
   curve reads low, and the page says so.

## A run

1. Engine warm, 3rd gear, about 1500 rpm, level road.
2. **START RUN**, then full throttle, and hold it. It has to cover 600 rpm or more.
3. Lift off to finish. The curve appears, and is saved on the Pi in `dyno_runs/`.

- **AVERAGE** averages the last two runs. Do one each way along the same road: slope and
  wind then cancel.
- **COMPARE** keeps this run as a dashed curve for later ones, also after a restart. Tap
  it again (KEPT) to drop it.
- **TO USB** copies the run as a CSV: rpm, kW, hp, Nm, lambda, boost, injected fuel.

## How it is worked out

    wheel power = weight x 1.04 x speed x (acceleration + a + b x speed^2)
    torque      = power / engine speed

- Acceleration comes from rpm, which the ECU gives to 1 rpm, through the speed / rpm
  ratio measured in the same run. A gear change or slipping clutch is refused.
- `a` and `b` are the tyre and air losses from the coast test.
- 1.04 is an assumption: 4 % for spinning up the wheels and tyres.
- Boost is worked out from the MAP air mass, which arrives more often than the pressure.
- Lambda is MAF air / injected fuel / 14.5. It is not a sensor in the exhaust.

## What it is worth

In simulation, with the readings timed and rounded as in the truck, it finds a known
torque curve to about 1 %. On the road these matter more:

| | Error |
|---|---|
| Weight wrong by 5 % | 5 % |
| Speed wrong by 1 % | 2 % |
| 1 % slope, 2200 kg, 90 km/h | 5.4 kW, cancels by averaging both ways |
| Spinning up the engine itself | not counted, so 3rd gear reads a little low |

So trust it for **before and after** on the same road, weight and weather, and only as a
guide for the absolute figure. Do two or three runs first to see how well they repeat:
a change smaller than that spread is not a real one.

**Drive loss** in SETUP divides the result by (1 - loss) to estimate flywheel figures.
It is a guess unless you know it for your truck. 0 shows power at the wheels.
