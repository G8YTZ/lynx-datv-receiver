# Both tuners of a USB PicoTuner

The BATC's Longmynd runs one tuner. [longmynd-rs](https://github.com/OpenHamShack/ohs-longmynd-rs) (GPL-3.0, Brian Henderson's port of it to Rust) also runs a PicoTuner's second one, with `--second FREQ SR`. `slave/install.sh --local --two-tuners` builds commit `24135cf` of it, with one change of ours.

**`two-tuners.patch` (GPL-3.0, as longmynd-rs):** Longmynd resets the whole NIM when tuner 1 has heard nothing for 5 seconds. With two tuners, that broke tuner 2's picture every 5 seconds for as long as tuner 1 was quiet. Now each tuner has its own timer. While one is receiving, the quiet one is re-tuned by itself; the full reset is kept for when neither is receiving.

**`two-tuners-tests.patch`:** The proof, for longmynd-rs's own simulator. Not needed to build it. To run it:

```
git clone https://github.com/OpenHamShack/ohs-longmynd-rs.git && cd ohs-longmynd-rs && git checkout 24135cf
patch -p1 < two-tuners.patch && patch -p1 < two-tuners-tests.patch
cargo test --locked -p longmynd-equiv --test two_tuners
```

**Not proven yet:** The second tuner on a real PicoTuner. longmynd-rs's author has tried one tuner on real hardware (`hwruns/`), and both only in the simulator.

**If it fails:** After three failures running, tuner 1 goes back to its usual Longmynd by itself, and Lynx shows tuner 2 as stopped. Unplugging the PicoTuner and plugging it in again gives both another chance.
