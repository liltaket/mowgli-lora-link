# RTK correction simulation

Simulates a sparse correction link on real data. The base-station
observations are thinned the way a low-rate link would deliver them, and an
open RTK engine shows what that does to the rover's fix:

- longer correction intervals;
- lost epochs, random or in bursts, or one lost packet per constellation;
- less content: fewer constellations, a satellite cap, single frequency.

RTKLIB (RTKLIB-EX, the demo5 line) processes a static rover in kinematic
mode, forward only. Results and interpretation are in
[docs/research/RTK_CORRECTION_SIM.md](../../docs/research/RTK_CORRECTION_SIM.md).

Everything here is simulation. RTKLIB is not the u-blox F9P or Unicore UM98x
RTK engine.

## Files

| File | Purpose |
| --- | --- |
| `rinex3.py` | RINEX 3/4 observation filter: signals, constellations, satellite cap by CNR, interval, loss models. Stdlib only, also a CLI. |
| `rtkconf.py` | rnx2rtkp configuration generator (F9P-like demo5 settings, forward only). |
| `fetch.py` | Downloads the public data and merges each window's 15-minute files. |
| `simulate.py` | Variant list, runner (`run`), pairing check against stock RTKLIB (`pairing`), report (`report`). |
| `metrics.py` | Solution parsing, fix ratio, error percentiles, wrong fixes, time to first fix, pairing check. |
| `patches/rnx2rtkp-realtime-pairing.patch` | Makes rnx2rtkp use only past base epochs (see below). |
| `test_*.py` | Unit tests on synthetic data; no network, no RTKLIB. |

## Real-time pairing patch

Stock rnx2rtkp (forward pass, `misc-timeinterp=off`) pairs each rover epoch
with the base epoch *nearest in time*, which is often a later one. With
`misc-timeinterp=on` it takes the first base epoch at or after the rover
epoch and interpolates. Both use future corrections, which a real rover
never has. The patch changes the forward pass of `inputobs()` in
`src/postpos.c`:

- Each rover epoch uses the latest base epoch at or before it.
- Before the first base epoch, the rover epoch has no base data.
- `pos2-maxage` (60 s here) still rejects data that is too old.

The backward and combined passes are unchanged and must not be used with it.

`simulate.py pairing` checks the patch: for every float or fixed epoch, the
reported age of differential must equal the rover time minus the latest
earlier base epoch. `report` repeats the check for every variant.

## Reproduce

Requirements: Linux, gcc, make, git, curl, Python 3.10 or newer. About 2 GB
of disk. The full run takes about 1.5 hours with 15 parallel jobs. Paths
below use `<workdir>` for a scratch directory outside the repository. Run
the Python commands from the repository root.

1. Build RTKLIB-EX 2.5.1 (commit `62d4677`), stock and patched. The upstream
   makefile links `libgfortran`, which rnx2rtkp does not need, so override
   `LDLIBS`:

   ```sh
   mkdir -p <workdir>/dl <workdir>/bin
   git clone --depth 1 --branch v2.5.1 https://github.com/rtklibexplorer/RTKLIB.git <workdir>/dl/rtklib
   cp -r <workdir>/dl/rtklib <workdir>/dl/rtklib-rt
   git -C <workdir>/dl/rtklib-rt apply "$PWD/tools/rtk_sim/patches/rnx2rtkp-realtime-pairing.patch"
   make -C <workdir>/dl/rtklib/app/consapp/rnx2rtkp/gcc LDLIBS=-lm
   make -C <workdir>/dl/rtklib-rt/app/consapp/rnx2rtkp/gcc LDLIBS=-lm
   cp <workdir>/dl/rtklib/app/consapp/rnx2rtkp/gcc/rnx2rtkp <workdir>/bin/rnx2rtkp_stock
   cp <workdir>/dl/rtklib-rt/app/consapp/rnx2rtkp/gcc/rnx2rtkp <workdir>/bin/rnx2rtkp_rt
   ```

2. Build CRX2RNX 4.2.0, the Hatanaka decompressor, from the GSI source
   archive. Its SHA-256 was
   `9a452d2908a27c5b3152cc424e048847221c065e97f6b1f1a585c7b0c34fbace` when
   this study downloaded it:

   ```sh
   curl -fL -o <workdir>/dl/RNXCMP_4.2.0_src.tar.gz https://terras.gsi.go.jp/ja/crx2rnx/RNXCMP_4.2.0_src.tar.gz
   tar -C <workdir>/dl -xzf <workdir>/dl/RNXCMP_4.2.0_src.tar.gz
   gcc -O2 -std=c99 <workdir>/dl/RNXCMP_4.2.0_src/source/crx2rnx.c -o <workdir>/bin/CRX2RNX
   ```

3. Download the data: four 2-hour windows of two station pairs, broadcast
   navigation and the IGS ANTEX file, about 1.5 GB after expansion.
   `manifest.json` records the SHA-256 of every downloaded file:

   ```sh
   python3 -m tools.rtk_sim.fetch --data-dir <workdir>/data --crx2rnx <workdir>/bin/CRX2RNX
   ```

4. Run every variant, check the pairing against stock RTKLIB, and write the
   report (`<workdir>/sim/report.md` and `summary.json`):

   ```sh
   python3 -m tools.rtk_sim.simulate run --workdir <workdir>/sim --data-dir <workdir>/data \
       --rnx2rtkp <workdir>/bin/rnx2rtkp_rt --jobs 15
   python3 -m tools.rtk_sim.simulate pairing --workdir <workdir>/sim --data-dir <workdir>/data \
       --rnx2rtkp <workdir>/bin/rnx2rtkp_rt --stock-rnx2rtkp <workdir>/bin/rnx2rtkp_stock \
       --window mar-a --variant D0-2s --variant D0-15s --variant D0-5s-loss30
   python3 -m tools.rtk_sim.simulate report --workdir <workdir>/sim
   ```

   `run` skips variants that are already done; `--window` and `--variant`
   (glob) select a subset.

The filter also works on its own, for example to build a GPS+Galileo base
file every 3 s with 8 satellites per constellation and 30 % random loss:

```sh
python3 -m tools.rtk_sim.rinex3 base.obs out.obs --systems GE --cap 8 --kinds CLS \
    --interval 3 --loss random --loss-rate 0.3 --seed 1
```

## Tests

```sh
python3 -m unittest discover -s tools/rtk_sim -t .
```
