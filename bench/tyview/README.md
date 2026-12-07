# Compare UHDI with native Tywaves

Run both Chisel toolchains on the same Scala source. The UHDI side compiles
with debug intrinsics and projects the resulting JSON into Tywaves HGLDD.
The native side elaborates with `new ChiselStage(withDebug = true)` and
compiles with rameloni firtool 0.1.5 using `-O=debug -g --emit-hgldd`.

Verilator runs the two netlists with the same inputs for 40 cycles. Each
Tywaves reader rewrites its own simulation VCD. The runner compares scope
paths and types, variable names, types, constructor parameters, field layout,
enum tables and values at the union of timestamps. Missing native variables
and mismatches fail the run. Extra UHDI variables are counted separately.

## Run

Build the two readers from the checked-in lockfile. Run from the repository root.

```sh
cargo build --release --locked --manifest-path bench/tyview/tydump/Cargo.toml
cargo build --release --locked --manifest-path bench/tyview/tydump/Cargo.toml \
  --no-default-features --features native --target-dir bench/tyview/tydump/target/native
FIRTOOL=/path/to/uhdi/firtool TYWAVES_FIRTOOL=/path/to/native/firtool \
  python bench/tyview/run.py
```

Pass fixture names to select individual designs, for example `HierInline Fifo`.
`TYDUMP` and `NATIVE_TYDUMP` override the binary paths. The bench needs
Verilator, scala-cli, the converter's Python dependencies, and both Chisel
artifacts and compiler plugins available to scala-cli. The UHDI pipeline uses
Chisel commit `0422e52a` with Scala 2.13.18. The native pipeline uses Chisel
`6.4.3-tywaves-SNAPSHOT` with Scala 2.13.14. Override artifact coordinates with
`UHDI_BENCH_UHDI_CHISEL`, `UHDI_BENCH_UHDI_PLUGIN`, or the corresponding
`UHDI_BENCH_TYWAVES_*` environment variables.

The intermediate Verilog, HGLDD, simulations and typed waves are saved under
`bench/.cache/tyview/<fixture>/{ours,native}`. Use a separate `TYVIEW_WORK`
directory to retain a run.

The user-facing compile and view commands are in [typed-waves](../typed-waves/README.md).
